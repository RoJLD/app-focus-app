"""The focus app on the hub's bus (focus_connector.bus): hub/focus/session_fin once per outcome the ledger recorded,
against a stand-in MQTT broker (a few packets of MQTT 3.1.1, like the hub's Mosquitto: one identity, one password,
a PUBACK per QoS 1 message); off without HUB_BUS_URL or a password, a broker away delaying nothing."""

import json
import socket
import struct
import sys
import threading
import time

import pytest
from test_connector import FAKE, call, env, event_for, ledger_lines  # noqa: F401  (env: a fixture)

from focus_connector import bus, connector, mapping, server

# a made-up value, for the stand-in broker only
SECRET = "stand-in-broker-value"  # gitleaks:allow


def _string(body: bytes, at: int) -> tuple[str, int]:
    n = struct.unpack_from("!H", body, at)[0]
    return body[at + 2:at + 2 + n].decode("utf-8"), at + 2 + n


PUBLISHERS = ("plantes", "envies", "demo-troupe", "demo-notebook", "demo-director")   # the other apps the tests speak for


class Broker:
    """A stand-in broker on a free loopback port: it admits ``user``, Plantes' and Envies' identities with ``SECRET``
    (CONNACK 5 otherwise), keeps each PUBLISH (topic, qos, retain, payload), answers PUBACK and hands it on at QoS 1 to
    the clients subscribed to that topic (SUBACK, PINGRESP, their PUBACKs kept in ``acked``); a retained PUBLISH is
    kept as its topic's state (an empty one clears it) and handed to each later subscriber; ``refuse`` makes it refuse
    every identity, ``refuse_reads`` every subscription (SUBACK 0x80), ``drop_readers()`` closes the subscribers'
    connections."""

    def __init__(self, user="focus"):
        self.user, self.refuse, self.refuse_reads = user, False, False
        self.messages, self.logins, self.acked, self.subscribed = [], [], [], []
        self.retained: dict[str, bytes] = {}
        self.readers: dict = {}          # a subscriber's connection -> its topic filters
        self.send_lock = threading.Lock()
        self.next_id = 100
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.url = f"mqtt://127.0.0.1:{self.port}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        with conn:
            try:
                first, body = bus.read_packet(conn)
                assert first == 0x10
                at = 2 + 4 + 1          # "MQTT", the level
                flags = body[at]
                at += 1 + 2             # flags, keep-alive
                _, at = _string(body, at)
                user, at = _string(body, at) if flags & 0x80 else ("", at)
                password, at = _string(body, at) if flags & 0x40 else ("", at)
                self.logins.append(user)
                ok = not self.refuse and user in (self.user, *PUBLISHERS) and password == SECRET
                conn.sendall(b"\x20\x02\x00" + (b"\x00" if ok else b"\x05"))
                if not ok:
                    return
                while True:
                    first, body = bus.read_packet(conn)
                    if first >> 4 == 14:   # DISCONNECT
                        return
                    self._packet(conn, user, first, body)
            except (bus.BusError, OSError):
                return
            finally:
                self.readers.pop(conn, None)

    def _packet(self, conn, user, first, body):
        """A packet after CONNECT: PUBLISH (kept, PUBACK, handed on), SUBSCRIBE, PINGREQ, a subscriber's PUBACK."""
        kind = first >> 4
        if kind == 3:
            qos, retain = (first >> 1) & 3, first & 1
            topic, at = _string(body, 0)
            pid = struct.unpack_from("!H", body, at)[0]
            payload = body[at + 2:]
            try:
                msg = json.loads(payload)
            except ValueError:
                msg = None
            self.messages.append({"topic": topic, "qos": qos, "retain": retain, "msg": msg})
            self._send(conn, b"\x40\x02" + struct.pack("!H", pid))
            if retain:
                self.retained[topic] = payload
            self.inject(topic, payload)
        elif kind == 8:   # SUBSCRIBE: one filter at QoS 1
            pid = struct.unpack_from("!H", body, 0)[0]
            topic, _ = _string(body, 2)
            self.subscribed.append((user, topic))
            if not self.refuse_reads:
                self.readers.setdefault(conn, []).append(topic)
            self._send(conn, b"\x90\x03" + struct.pack("!H", pid) + (b"\x80" if self.refuse_reads else b"\x01"))
            if not self.refuse_reads and self.retained.get(topic):   # the topic's state, at each subscription
                self.next_id += 1
                self._send(conn, bus.publish_packet(topic, self.retained[topic], self.next_id))
        elif kind == 12:  # PINGREQ
            self._send(conn, b"\xd0\x00")
        elif kind == 4:   # a subscriber's PUBACK
            self.acked.append(struct.unpack_from("!H", body, 0)[0])

    def _send(self, conn, data):
        with self.send_lock:
            conn.sendall(data)

    def inject(self, topic, payload: bytes):
        """Hand ``payload`` on ``topic`` to its subscribers, at QoS 1, as the broker does with a message it took."""
        for conn, filters in list(self.readers.items()):
            if topic in filters:
                self.next_id += 1
                try:
                    self._send(conn, bus.publish_packet(topic, payload, self.next_id))
                except OSError:
                    pass

    def publish_retained(self, user, topic, payload: bytes):
        """``user`` publishes ``payload`` on ``topic`` at QoS 1, retained, as a hub app's kit does for a state."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            bus._login(sock, user, SECRET)
            sock.sendall(bus._packet(0x33, bus._string(topic) + struct.pack("!H", 1) + payload))
            first, _ = bus.read_packet(sock)
            assert first >> 4 == 4
            sock.sendall(bus.DISCONNECT)

    def drop_readers(self):
        for conn in list(self.readers):
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.readers.pop(conn, None)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)     # Linux: close() alone leaves the blocked accept() listening
        except OSError:
            pass                                     # Windows refuses it on a listening socket
        self.sock.close()


@pytest.fixture
def broker():
    b = Broker()
    yield b
    b.close()


def until(fn, s=5.0):
    t0 = time.time()
    while not fn():
        if time.time() - t0 > s:
            raise AssertionError("timed out")
        time.sleep(0.02)


EVENT = event_for("019378a0-1000-7000-8000-000000000009")


# --- off: the app carries on and says why ---

@pytest.mark.parametrize("environ, why", [
    ({}, "HUB_BUS_URL is not set"),
    ({"HUB_BUS_URL": "mqtt://127.0.0.1:1883"}, "HUB_BUS_PASSWORD is not set"),
    ({"HUB_BUS_URL": "ws://127.0.0.1:9001", "HUB_BUS_PASSWORD": SECRET}, "only mqtt://"),
])
def test_without_a_url_or_a_password_the_bus_is_off_and_says_why(environ, why):
    b = bus.Bus.from_env(environ)
    assert not b.enabled and why in b.why
    assert b.publish_session_fin(EVENT) is False
    status = b.status()
    assert status["enabled"] is False and why in status["why"] and "url" not in status


def test_the_identity_s_own_password_variable_wins_over_hub_bus_password():
    # on the owner's PC HUB_BUS_PASSWORD is the hub bridge's; the identity's own variable comes first (kit 0.20.0)
    own = bus.Bus.from_env({"HUB_BUS_URL": "mqtt://h:1", "HUB_BUS_PASSWORD_FOCUS": SECRET, "HUB_BUS_PASSWORD": "other"})
    assert own.enabled and own.password == SECRET
    assert bus.Bus.from_env({"HUB_BUS_URL": "mqtt://h:1", "HUB_BUS_PASSWORD": SECRET}).password == SECRET
    other = bus.Bus.from_env({"HUB_BUS_URL": "mqtt://h:1", "HUB_BUS_USER": "focus-2", "HUB_BUS_PASSWORD_FOCUS_2": SECRET})
    assert other.user == "focus-2" and other.password == SECRET
    assert bus.password_var("focus") == "HUB_BUS_PASSWORD_FOCUS"
    assert own.status()["password_from"] == "HUB_BUS_PASSWORD_FOCUS"


def test_the_brain_s_secrets_store_comes_first_as_hub_ps1_launch_reads_it(tmp_path):
    # brain up focus never passes through hub.ps1 launch (the hub's ADR-069): the connector reads the store itself
    store = tmp_path / "brain" / "secrets"
    store.mkdir(parents=True)
    (store / "hub-bus-focus").write_text(SECRET + "\n", encoding="utf-8")
    environ = {"HUB_BUS_URL": "mqtt://h:1", "BRAIN_HOME": str(tmp_path / "brain"), "HUB_BUS_PASSWORD_FOCUS": "older",
               "HUB_BUS_PASSWORD": "the bridge's"}
    b = bus.Bus.from_env(environ)
    assert b.enabled and b.password == SECRET and b.status()["password_from"] == "store"
    assert SECRET not in json.dumps(b.status())
    # the home's .brain when BRAIN_HOME is not set; BRAIN_SECRET_HUB_BUS_FOCUS names another file
    (tmp_path / "home" / ".brain" / "secrets").mkdir(parents=True)
    (tmp_path / "home" / ".brain" / "secrets" / "hub-bus-focus").write_text(SECRET, encoding="utf-8")
    assert bus.Bus.from_env({"HUB_BUS_URL": "mqtt://h:1", "USERPROFILE": str(tmp_path / "home")}).password == SECRET
    named = tmp_path / "elsewhere.txt"
    named.write_text("named", encoding="utf-8")
    assert bus.Bus.from_env({**environ, "BRAIN_SECRET_HUB_BUS_FOCUS": str(named)}).password == "named"
    # an empty or too large file is passed over: the identity's variable, then HUB_BUS_PASSWORD
    (store / "hub-bus-focus").write_text("", encoding="utf-8")
    assert bus.Bus.from_env(environ).password == "older"
    (store / "hub-bus-focus").write_bytes(b"x" * (bus.SECRET_MAX_BYTES + 1))
    assert bus.Bus.from_env({k: v for k, v in environ.items() if k != "HUB_BUS_PASSWORD_FOCUS"}).password == "the bridge's"
    # an environment that names no home never reads the real store
    assert bus.secret_path("hub-bus-focus", {}) is None
    off = bus.Bus.from_env({"HUB_BUS_URL": "mqtt://h:1"})
    assert not off.enabled and "hub-bus-focus" in off.why and off.status()["enabled"] is False


def test_the_identity_is_focus_unless_hub_bus_user_names_another():
    assert bus.Bus.from_env({"HUB_BUS_URL": "mqtt://h:1", "HUB_BUS_PASSWORD": SECRET}).user == "focus"
    assert bus.Bus.from_env({"HUB_BUS_URL": "mqtt://h:1", "HUB_BUS_PASSWORD": SECRET, "HUB_BUS_USER": "x"}).user == "x"


def test_the_status_never_shows_a_password_given_in_the_url():
    b = bus.Bus("mqtt://focus:leak@127.0.0.1:1883", "focus", SECRET)  # a made-up value  # gitleaks:allow
    assert b.status()["url"] == "mqtt://127.0.0.1:1883"
    assert "leak" not in json.dumps(b.status()) and SECRET not in json.dumps(b.status())


# --- the message ---

def test_session_fin_is_the_catalogue_s_v1_message():
    m = bus.session_fin(EVENT)
    assert (m["type"], m["source"], m["version"]) == ("session_fin", "focus", 1)
    assert m["ts"] == "2026-01-01T09:25:00.000Z" == m["data"]["endedAt"]
    assert m["data"]["startedAt"] == "2026-01-01T09:00:00.000Z"
    # the hub's ADR-019: the required fields, then the optional ones; no task, no device
    assert {k: m["data"][k] for k in ("sessionId", "minutes", "outcome")} == {
        "sessionId": EVENT["session_id"], "minutes": 25, "outcome": "completed"}
    assert m["data"]["eventId"] == EVENT["event_id"]
    assert set(m["data"]) == {"sessionId", "minutes", "outcome", "eventId", "startedAt", "endedAt"}


def test_a_long_payload_gets_a_multi_byte_length():
    pkt = bus.publish_packet("hub/focus/session_fin", b"x" * 300, 1)
    assert pkt[0] == 0x32 and pkt[1] & 0x80 and len(pkt) == 1 + 2 + 2 + len("hub/focus/session_fin") + 2 + 300


# --- against the stand-in broker ---

def test_one_message_at_qos_1_not_retained_on_hub_focus_session_fin(broker):
    b = bus.Bus(broker.url, "focus", SECRET)
    assert b.publish_session_fin(EVENT) is True
    until(lambda: broker.messages)
    got = broker.messages[0]
    assert (got["topic"], got["qos"], got["retain"]) == ("hub/focus/session_fin", 1, 0)
    assert got["msg"] == bus.session_fin(EVENT)
    until(lambda: b.status()["sent"] == 1)
    assert b.status()["pending"] == 0 and b.status()["last_error"] is None
    b.stop()


def test_a_refused_identity_keeps_the_message_and_says_why_then_sends_it(broker):
    broker.refuse = True
    b = bus.Bus(broker.url, "focus", SECRET, retry_s=3600)
    b._start = lambda: None            # no thread: the test flushes
    b.publish_session_fin(EVENT)
    assert b.flush() == 0
    assert "not authorized" in b.status()["last_error"] and b.status()["pending"] == 1
    broker.refuse = False
    assert b.flush() == 1 and broker.messages and b.status()["pending"] == 0


def test_a_broker_away_delays_nothing_and_old_messages_are_dropped():
    s = socket.create_server(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                          # a port nobody listens on
    now = [1000.0]
    b = bus.Bus(f"mqtt://127.0.0.1:{port}", "focus", SECRET, clock=lambda: now[0], max_age_s=60)
    b._start = lambda: None
    t0 = time.time()
    b.publish_session_fin(EVENT)
    assert time.time() - t0 < 0.5
    assert b.flush() == 0 and b.status()["last_error"] and b.status()["pending"] == 1
    now[0] += 61
    assert b.flush() == 0 and b.status()["pending"] == 0 and b.status()["dropped"] == 1


# --- the connector: once per outcome recorded ---

@pytest.fixture
def linked(env, broker):  # noqa: F811
    conn = connector.Connector(FAKE, env["state"], now_ms=lambda: 1_767_258_000_000,
                               bus=bus.Bus(broker.url, "focus", SECRET))
    httpd = server.serve(conn, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield {**env, "conn": conn, "port": httpd.server_address[1], "broker": broker}
    conn.stop()
    httpd.shutdown()
    httpd.server_close()


def test_an_outcome_recorded_is_announced_once_and_a_replay_is_not(linked):
    tid = mapping.task_id("brain:x:y")
    _, first = call(linked["port"], "POST", "/api/outcomes", event_for(tid))
    assert first["status"] == "recorded"
    until(lambda: linked["broker"].messages)
    _, second = call(linked["port"], "POST", "/api/outcomes", event_for(tid))
    assert second["status"] == "duplicate"
    time.sleep(0.3)
    assert len(linked["broker"].messages) == 1 and len(ledger_lines(linked)) == 1
    assert linked["broker"].messages[0]["msg"]["data"]["eventId"] == event_for(tid)["event_id"]
    _, health = call(linked["port"], "GET", "/api/health")
    assert health["bus"]["enabled"] and health["bus"]["sent"] == 1


def test_an_energy_chosen_after_the_end_is_recorded_and_not_announced(linked):
    tid = mapping.task_id("brain:x:y")
    end = event_for(tid)
    call(linked["port"], "POST", "/api/outcomes", end)
    energy = {**end, "event_id": "0193a6f2-7c1e-7b3a-9f10-2c5d8e7f6a99", "started_at_ms": end["ended_at_ms"],
              "actual_min": 0, "outcome": "paused", "post_energy": 5, "card_results": []}
    status, body = call(linked["port"], "POST", "/api/outcomes", energy)
    assert status == 200 and body["status"] == "recorded"
    until(lambda: linked["broker"].messages)
    time.sleep(0.3)
    assert len(linked["broker"].messages) == 1
    assert [(line["minutes"], line["post_energy"]) for line in ledger_lines(linked)][1] == (0, 5)


def test_an_outcome_refused_by_the_contract_is_not_announced(linked):
    status, _ = call(linked["port"], "POST", "/api/outcomes", {"event_id": "x"})
    assert status == 422
    time.sleep(0.2)
    assert linked["broker"].messages == []


def test_the_connector_without_a_bus_reports_it_off(env):  # noqa: F811
    conn = connector.Connector(FAKE, env["state"], now_ms=lambda: 1_767_258_000_000)
    assert conn.health()["bus"] == {"enabled": False, "why": "HUB_BUS_URL is not set", "topic": bus.TOPIC,
                                    "pending": 0, "sent": 0, "dropped": 0, "last_error": None, "reads": []}


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
