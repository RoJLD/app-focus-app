# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The focus app on the hub's bus (the hub's ``docs/bus.md``, ADR-015 and ADR-019 there; ADR of this repo of 2026-12-07):
``hub/focus/session_fin`` once per session outcome the Brain's ledger recorded, so that another app (Radar's reward
mode) learns that a session ended.

The bus adds a link and never holds the app's data: the outcome is in the ledger before anything is sent. With no
``HUB_BUS_URL``, or no password, :class:`Bus` is off, says why (``status()``, ``/api/health``) and does nothing.

The client is a few packets of MQTT 3.1.1 over a plain socket (CONNECT, PUBLISH at QoS 1, PUBACK, DISCONNECT), so
the connector still needs no third-party package. It publishes from one background thread, never from the request
that recorded the outcome: a broker away delays nothing. A message the broker did not take is retried every
``retry_s`` seconds while it is younger than ``max_age_s``; after that it is dropped and the status says so. The
queue lives in memory: a restart forgets what was not sent (the ledger still has every outcome).

It also reads (ADR of this repo of 2026-12-08): :meth:`Bus.listen` keeps one connection open per topic filter
(:class:`Reader`: SUBSCRIBE at QoS 1, PUBACK for each message, PINGREQ to keep it alive, a new connection after a
loss), so that Plantes' ``hub/plantes/pause`` reaches the break screen (:mod:`.plantes`), and Envies' retained pool
``hub/envies/etat/recompenses`` the reward offer (:mod:`.rewards`, which publishes the owner's pick on
``hub/focus/recompense_choisie`` through :meth:`Bus.publish`), and the theatre apps' agendas, moved sessions and
texts to learn (:mod:`.theatre`). The broker's ACL lets an identity read what the hub's
registry lists it as a consumer of.

Configuration, from the environment of ``focus-connector serve``:

- ``HUB_BUS_URL``: ``mqtt://127.0.0.1:1883`` (only ``mqtt://``: the hub's broker listens on the loopback);
- ``HUB_BUS_USER``: the identity, ``focus`` by default (the hub's ``apps/focus.json``);
- the identity's password, looked up as the hub's ``hub.ps1 launch`` does (ADR-069 there), since the focus stack
  starts by ``brain up focus`` and never passes through that launch: first the brain's secrets store,
  ``hub-bus-focus`` (``hub-bus-<id>``; the file ``BRAIN_SECRET_HUB_BUS_FOCUS`` names, else
  ``%BRAIN_HOME%\\secrets\\hub-bus-focus``, else ``~/.brain/secrets/hub-bus-focus``, the hub's ADR-038), then
  ``HUB_BUS_PASSWORD_FOCUS`` (``HUB_BUS_PASSWORD_<ID>``, the hub kit's per-app variable since kit 0.20.0), then
  ``HUB_BUS_PASSWORD``. On a machine running the hub's bridge, ``HUB_BUS_PASSWORD`` is the bridge's own: use the store
  or the per-app one. Its value is never printed; ``status()`` says where it came from (``password_from``).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import select
import socket
import struct
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

APP = "focus"
TOPIC = "hub/focus/session_fin"
TYPE, VERSION = "session_fin", 1
RETRY_S = 30.0
MAX_AGE_S = 3600.0
MAX_PENDING = 200
TIMEOUT_S = 5.0
KEEPALIVE_S = 30         # a reader's keep-alive: a PINGREQ every half of it, the broker silent for 1.5 of it is a loss
RECONNECT_S = 5.0        # a reader's first wait after a loss, doubled up to RECONNECT_MAX_S
RECONNECT_MAX_S = 60.0
TICK_S = 0.5             # how often a reader looks at its stop flag and its keep-alive

# CONNACK return codes (MQTT 3.1.1 §3.2.2.3)
_REFUSED = {1: "unacceptable protocol version", 2: "client id rejected", 3: "server unavailable",
            4: "bad user name or password", 5: "not authorized"}


class BusError(Exception):
    """The broker did not take a message: unreachable, refused the identity, or broke the protocol."""


def iso(ms: int) -> str:
    """An instant in milliseconds as ISO 8601 UTC with milliseconds, as the hub's kit writes ``ts``."""
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def session_fin(event: Mapping) -> dict:
    """The bus message of a recorded outcome (a valid ``session_outcome_event``): the envelope ``{type, source, ts,
    version, data}`` with the catalogue's ``focus/session_fin`` v1 data; ``ts`` is the session's end. No task title,
    no device: the data says that a session ended, not what it was about."""
    return {
        "type": TYPE, "source": APP, "ts": iso(event["ended_at_ms"]), "version": VERSION,
        "data": {
            "sessionId": event["session_id"], "minutes": event["actual_min"], "outcome": event["outcome"],
            "eventId": event["event_id"], "startedAt": iso(event["started_at_ms"]),
            "endedAt": iso(event["ended_at_ms"]),
        },
    }


def read_envelope(payload: bytes, type_: str, source: str, version: int) -> dict | None:
    """The message read from ``payload`` when its envelope is ``source``'s ``type_`` at major ``version``, else None.

    The hub's contract 1 carries an integer ``version``; contract 2 (a newer kit: an ``event_id``, a ``schema_version``
    such as ``"1.0.0"``) is read the same way, by its major (the hub's ``docs/bus.md``)."""
    try:
        msg = json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(msg, dict) or (msg.get("type"), msg.get("source")) != (type_, source):
        return None
    if any(k in msg for k in ("event_id", "schema_version", "ledger_bucket")):
        major = str(msg.get("schema_version", "")).split(".")[0]
        return msg if major == str(version) else None
    got = msg.get("version")
    return msg if isinstance(got, int) and not isinstance(got, bool) and got == version else None


# --- MQTT 3.1.1, the few packets a publisher needs ---

def _string(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def _packet(first: int, body: bytes) -> bytes:
    n, length = len(body), bytearray()
    while True:
        byte, n = n % 128, n // 128
        length.append(byte | (0x80 if n else 0))
        if not n:
            return bytes([first]) + bytes(length) + body


def connect_packet(client_id: str, user: str, password: str, keepalive: int = 30) -> bytes:
    flags = 0x80 | 0x40 | 0x02   # user name, password, clean session
    head = _string("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive)
    return _packet(0x10, head + _string(client_id) + _string(user) + _string(password))


def publish_packet(topic: str, payload: bytes, packet_id: int) -> bytes:
    return _packet(0x32, _string(topic) + struct.pack("!H", packet_id) + payload)   # QoS 1, not retained


def subscribe_packet(topic_filter: str, packet_id: int) -> bytes:
    return _packet(0x82, struct.pack("!H", packet_id) + _string(topic_filter) + b"\x01")   # QoS 1 at most


def puback_packet(packet_id: int) -> bytes:
    return b"\x40\x02" + struct.pack("!H", packet_id)


def parse_publish(first: int, body: bytes) -> tuple[str, int, int | None, bytes]:
    """A PUBLISH packet's (topic, QoS, packet id or None at QoS 0, payload)."""
    qos = (first >> 1) & 3
    if len(body) < 2:
        raise BusError("malformed PUBLISH")
    n = struct.unpack_from("!H", body, 0)[0]
    at = 2 + n
    if len(body) < at + (2 if qos else 0):
        raise BusError("malformed PUBLISH")
    try:
        topic = body[2:at].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BusError("malformed PUBLISH topic") from exc
    packet_id = None
    if qos:
        packet_id = struct.unpack_from("!H", body, at)[0]
        at += 2
    return topic, qos, packet_id, body[at:]


PINGREQ = b"\xc0\x00"
DISCONNECT = b"\xe0\x00"


def _read(sock: socket.socket, n: int) -> bytes:
    out = b""
    while len(out) < n:
        chunk = sock.recv(n - len(out))
        if not chunk:
            raise BusError("the broker closed the connection")
        out += chunk
    return out


def read_packet(sock: socket.socket) -> tuple[int, bytes]:
    """One packet: (its first byte, its body)."""
    first = _read(sock, 1)[0]
    length, shift = 0, 0
    while True:
        byte = _read(sock, 1)[0]
        length += (byte & 0x7F) << shift
        if not byte & 0x80:
            break
        shift += 7
        if shift > 21:
            raise BusError("malformed remaining length")
    return first, _read(sock, length)


def _login(sock: socket.socket, user: str, password: str, keepalive: int = 30) -> None:
    """CONNECT, then the broker's CONNACK; BusError when it refuses."""
    sock.sendall(connect_packet(f"{APP}-{uuid.uuid4().hex[:8]}", user, password, keepalive))
    first, body = read_packet(sock)
    if first >> 4 != 2 or len(body) != 2:
        raise BusError("no CONNACK from the broker")
    if body[1]:
        raise BusError(f"the broker refused the identity {user}: {_REFUSED.get(body[1], body[1])}")


def send_once(host: str, port: int, user: str, password: str, topic: str, payload: bytes,
              timeout: float = TIMEOUT_S) -> None:
    """Connect, publish at QoS 1, wait for the broker's PUBACK, disconnect; BusError (or OSError) when not taken."""
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        _login(sock, user, password)
        packet_id = 1
        sock.sendall(publish_packet(topic, payload, packet_id))
        while True:
            first, body = read_packet(sock)
            if first >> 4 == 4 and body == struct.pack("!H", packet_id):
                break
            if first >> 4 not in (3, 9, 13):   # a message, a SUBACK or a PINGRESP would be ignored
                raise BusError(f"unexpected packet {first:#x} instead of PUBACK")
        try:
            sock.sendall(DISCONNECT)
        except OSError:
            pass


class Reader:
    """A subscription to one topic filter on a connection kept open, from its own background thread.

    Each message is acknowledged (PUBACK) and handed to ``handler(topic, payload)``, which answers whether it took it
    (a message it set aside counts in ``ignored``; an exception in it too, never in the thread). After a loss (the
    broker away, a refused identity, a refused subscription, a broker silent for 1.5 keep-alives) the reader waits
    ``retry_s`` seconds, doubled up to ``RECONNECT_MAX_S``, and connects again. The session is clean: what was
    published while it was away is not delivered (an event, not a state), but a retained state's last message is, at
    each subscription (the broker's rule)."""

    def __init__(self, host: str, port: int, user: str, password: str, topic: str,
                 handler: Callable[[str, bytes], bool], *, retry_s: float = RECONNECT_S,
                 keepalive: int = KEEPALIVE_S, timeout: float = TIMEOUT_S):
        self.host, self.port, self.user, self.password, self.topic = host, port, user, password, topic
        self.handler, self.retry_s, self.keepalive, self.timeout = handler, retry_s, keepalive, timeout
        self.connected = False
        self.received = self.ignored = self.connections = 0
        self.last_error: str | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name=f"focus-connector-bus-read {self.topic}",
                                            daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        delay = self.retry_s
        while not self._stop.is_set():
            before = self.connections
            try:
                self._session()
            except (OSError, BusError) as exc:
                with self._lock:
                    self.last_error = f"{type(exc).__name__}: {exc}"
            finally:
                with self._lock:
                    self.connected = False
            if self.connections > before:   # it was subscribed: the next loss starts the waits again
                delay = self.retry_s
            self._stop.wait(delay)
            delay = min(delay * 2, RECONNECT_MAX_S)

    def _session(self) -> None:
        """One connection: subscribe, then read until a loss (an exception) or the stop."""
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            sock.settimeout(self.timeout)
            _login(sock, self.user, self.password, self.keepalive)
            sock.sendall(subscribe_packet(self.topic, 1))
            while True:
                first, body = read_packet(sock)
                if first >> 4 == 9:        # SUBACK: the packet id, then one return code
                    if len(body) < 3 or body[2] == 0x80:
                        raise BusError(f"the broker refused the subscription to {self.topic}")
                    break
            with self._lock:
                self.connected, self.last_error = True, None
                self.connections += 1
            last_in = last_out = time.monotonic()
            while not self._stop.is_set():
                readable, _, _ = select.select([sock], [], [], TICK_S)
                now = time.monotonic()
                if readable:
                    first, body = read_packet(sock)
                    last_in = now
                    if first >> 4 == 3:
                        topic, qos, packet_id, payload = parse_publish(first, body)
                        if qos and packet_id is not None:
                            sock.sendall(puback_packet(packet_id))
                            last_out = now
                        self._deliver(topic, payload)
                if now - last_out >= self.keepalive / 2:
                    sock.sendall(PINGREQ)
                    last_out = now
                if now - last_in > self.keepalive * 1.5:
                    raise BusError("the broker went silent")
            try:
                sock.sendall(DISCONNECT)
            except OSError:
                pass

    def _deliver(self, topic: str, payload: bytes) -> None:
        try:
            taken = bool(self.handler(topic, payload))
        except Exception:   # noqa: BLE001  a reader's handler never stops the reading: counted as ignored
            taken = False
        with self._lock:
            self.received += 1
            if not taken:
                self.ignored += 1

    def status(self) -> dict:
        with self._lock:
            return {"topic": self.topic, "connected": self.connected, "received": self.received,
                    "ignored": self.ignored, "last_error": self.last_error}


def password_var(user: str) -> str:
    """The identity's own password variable, as the hub kit names it (``passwordVar`` in bus.js, kit 0.20.0)."""
    return "HUB_BUS_PASSWORD_" + "".join(c if c.isalnum() else "_" for c in user.upper())


SECRET_MAX_BYTES = 65536   # the hub's lib/secrets.ps1 $SecretMaxBytes


def secret_path(name: str, env: Mapping[str, str]) -> Path | None:
    """Where the brain's secrets store keeps ``name`` (the hub's ADR-038, ``Get-SecretPath``): the file
    ``BRAIN_SECRET_<NAME>`` names, else ``<BRAIN_HOME>/secrets/<name>``, else ``<home>/.brain/secrets/<name>``; None
    when ``env`` names no home (a test's environment: never the real store)."""
    override = env.get("BRAIN_SECRET_" + name.upper().replace("-", "_"))
    if override:
        return Path(override)
    home = env.get("BRAIN_HOME") or ""
    if not home:
        user_home = env.get("USERPROFILE") or env.get("HOME")
        if not user_home:
            return None
        home = str(Path(user_home) / ".brain")
    return Path(home) / "secrets" / name


def bus_password(user: str, env: Mapping[str, str]) -> tuple[str, str]:
    """The identity's password and where it came from (``store``, its own variable, ``HUB_BUS_PASSWORD``), or
    ("", "") when none has it; the order of the hub's ``Get-AppBusEnv``. A store file that is empty, too large or
    unreadable is passed over."""
    path = secret_path(f"hub-bus-{user}", env)
    try:
        if path is not None and path.is_file() and 0 < path.stat().st_size <= SECRET_MAX_BYTES:
            value = path.read_text(encoding="utf-8-sig").strip()
            if value:
                return value, "store"
    except (OSError, UnicodeDecodeError):
        pass
    for var in (password_var(user), "HUB_BUS_PASSWORD"):
        if env.get(var):
            return env[var], var
    return "", ""


class Bus:
    """The publisher. ``enabled`` False: ``why`` says why and ``publish_session_fin`` does nothing."""

    def __init__(self, url: str = "", user: str = APP, password: str = "", *, retry_s: float = RETRY_S,
                 max_age_s: float = MAX_AGE_S, sender: Callable[..., None] = send_once,
                 clock: Callable[[], float] = time.time):
        self.user, self.password, self.url = user or APP, password, url
        self.retry_s, self.max_age_s, self._sender, self._clock = retry_s, max_age_s, sender, clock
        self.host, self.port, self.why = "", 0, ""
        if not url:
            self.why = "HUB_BUS_URL is not set"
        else:
            parts = urlsplit(url)
            if parts.scheme != "mqtt" or not parts.hostname:
                self.why = f"HUB_BUS_URL {url!r}: only mqtt://host:port is supported"
            elif not password:
                self.why = (f"HUB_BUS_PASSWORD is not set: the brain's secrets store hub-bus-{self.user}, "
                            f"{password_var(self.user)} or HUB_BUS_PASSWORD (the identity {self.user}'s password, "
                            "set by the owner)")
            else:
                self.host, self.port = parts.hostname, parts.port or 1883
        self.enabled = not self.why
        self._pending: deque[tuple[float, str, bytes]] = deque()   # (queued at, topic, payload), oldest first
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.sent = self.dropped = 0
        self.last_error: str | None = None
        self.last_sent_at: float | None = None
        self.readers: list[Reader] = []
        self.password_from = "given" if password else ""   # from_env: store, the identity's variable, HUB_BUS_PASSWORD

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **kw) -> Bus:
        env = os.environ if env is None else env
        user = env.get("HUB_BUS_USER", "") or APP
        password, source = bus_password(user, env)
        bus = cls(env.get("HUB_BUS_URL", ""), user, password, **kw)
        bus.password_from = source
        return bus

    def publish_session_fin(self, event: Mapping) -> bool:
        """Queue the message of a recorded outcome; False when the bus is off."""
        return self.publish(TOPIC, session_fin(event))

    def publish(self, topic: str, message: Mapping) -> bool:
        """Queue ``message`` (an envelope) for ``topic``, at QoS 1, not retained (an event); False when the bus is
        off."""
        if not self.enabled:
            return False
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self._lock:
            self._pending.append((self._clock(), topic, payload))
            while len(self._pending) > MAX_PENDING:
                self._pending.popleft()
                self.dropped += 1
        self._start()
        self._wake.set()
        return True

    def flush(self) -> int:
        """Send what is pending now, oldest first, until one fails; the count sent. The background thread calls it;
        a test may too."""
        n = 0
        while True:
            with self._lock:
                while self._pending and self._clock() - self._pending[0][0] > self.max_age_s:
                    self._pending.popleft()
                    self.dropped += 1
                if not self._pending:
                    return n
                _, topic, payload = self._pending[0]
            try:
                self._sender(self.host, self.port, self.user, self.password, topic, payload)
            except (OSError, BusError) as exc:
                with self._lock:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                return n
            with self._lock:
                if self._pending and self._pending[0][2] is payload:
                    self._pending.popleft()
                self.sent += 1
                self.last_error, self.last_sent_at = None, self._clock()
            n += 1

    def _start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return

            def loop():
                while not self._stop.is_set():
                    self._wake.wait(self.retry_s)
                    self._wake.clear()
                    if not self._stop.is_set():
                        self.flush()

            self._thread = threading.Thread(target=loop, name="focus-connector-bus", daemon=True)
            self._thread.start()

    def listen(self, topic_filter: str, handler: Callable[[str, bytes], bool], **reader_kw) -> bool:
        """Read ``topic_filter`` from a background :class:`Reader` (``handler(topic, payload)`` per message, True when
        taken); False, and nothing started, when the bus is off."""
        if not self.enabled or self._stop.is_set():
            return False
        reader = Reader(self.host, self.port, self.user, self.password, topic_filter, handler, **reader_kw)
        with self._lock:
            self.readers.append(reader)
        reader.start()
        return True

    def reading(self, topic_filter: str) -> Reader | None:
        with self._lock:
            return next((r for r in self.readers if r.topic == topic_filter), None)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            readers = list(self.readers)
        for reader in readers:
            reader.stop()

    def status(self) -> dict:
        """What ``/api/health`` says of the bus: what it publishes, then ``reads``, one entry per topic it reads."""
        with self._lock:
            readers = list(self.readers)
            body = {"enabled": self.enabled, "why": self.why, "topic": TOPIC, "pending": len(self._pending),
                    "sent": self.sent, "dropped": self.dropped, "last_error": self.last_error}
        body["reads"] = [r.status() for r in readers]
        if self.enabled:
            body["url"], body["user"] = f"mqtt://{self.host}:{self.port}", self.user   # never a password in the URL
            body["password_from"] = self.password_from                                  # where, never what
        return body
