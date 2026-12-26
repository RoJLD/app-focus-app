# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The connector's HTTP server: the PWA, its calls and the session lease, on the loopback interface only (RISK-05:
nothing listens on the network; the phone's path is the network profile's, through Tailscale serve).

Routes:
- ``GET /`` (``/index.html``, ``/manifest.json``, ``/sw.js`` and its look): the PWA, served from this package, so it calls the
  API from its own origin;
- ``GET /api/tasks?since_ms=N``: fetchTasks, answered from the snapshot;
- ``GET /api/tasks/<task_id>``: one task (the tasks' ``fallback_url``);
- ``POST /api/outcomes``: applyOutcome, one ``SessionOutcomeEvent`` as JSON;
- ``GET /api/lease``: the current ``ActiveSessionLease`` (or null) and the server's ``now_ms``;
- ``POST /api/lease/claim``, ``/api/lease/heartbeat``, ``/api/lease/update``: ActiveSessionSync's writes
  (:mod:`.lease`); a refusal is HTTP 409 with ``conflict`` (held, lost, stale) and the current lease;
- ``GET /api/lease/events``: Server-Sent Events, ``event: lease`` with ``{now_ms, lease}`` at connect and at each
  change, a comment every 15 s;
- ``GET /api/health``: the snapshot's time and count, the last refresh's warning, the decks, the bus, the lease;
- ``GET /api/plantes/pause?session_id=S``: the round Plantes proposed for the break after session S (``round``, null
  when none came), whether the connector reads it (``reading``, ``why``) and Plantes' page (``plantes_url``);
- ``GET /api/rewards/offer?session_id=S``: up to three entries of Envies' reward pool offered after session S
  (``offer``, [] with the bus off or an empty pool), the entry picked (``picked``), ``reading``, ``why``;
- ``POST /api/rewards/pick``: ``{session_id, entry_id, event_id, device_id}``, the owner's pick, published once on
  ``hub/focus/recompense_choisie`` (:mod:`.rewards`);
- ``GET /api/theatre``: the next session the theatre apps announced (``next``) and the sessions that moved
  (``moves``), null and [] without them (:mod:`.theatre`);
- ``GET /api/me``: who is calling: the PC's own page (``local``), or a device and whether it is paired;
- ``POST /api/pair``: ``{code, name}``, a device's pairing (:mod:`.access`), its token set as a cookie;
- the PC's page only: ``POST /api/pair/new`` (a one-time code), ``GET /api/devices``, ``POST /api/devices/revoke``,
  ``POST /api/shutdown`` (``focus-connector stop``).

Who may call (:mod:`.access`): the PC's own page (a loopback ``Host`` of this port, no forwarding header, an
``Origin`` of its own or none), or, in the network profile, a request through the entry proxy (``Host`` the profile's
``via`` or origin host) from a paired device (its cookie), whose writes carry the profile's ``Origin`` and its own
device id. Anything else is refused with 0x02: a web page elsewhere, or a DNS rebinding, cannot read the queue nor write
the owner's ledger.
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import access, contracts, lease
from .connector import Connector

WEB = Path(__file__).with_name("web")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.json": ("manifest.json", "application/manifest+json"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/ui/look.js": ("ui/look.js", "text/javascript; charset=utf-8"),
    "/look.css": ("look.css", "text/css; charset=utf-8"),
    "/look.json": ("look.json", "application/json; charset=utf-8"),
    "/fonts/sora-700.woff2": ("fonts/sora-700.woff2", "font/woff2"),
}
LOOPBACK = ("127.0.0.1", "localhost", "[::1]")
MAX_BODY = 1 << 20
PING_S = lease.HEARTBEAT_MS / 1000   # an event stream's keep-alive comment
OPEN_TO_ANY_DEVICE = {"/api/me", "/api/pair"}             # a remote device not paired yet may call these
PC_ONLY = {"/api/pair/new", "/api/devices", "/api/devices/revoke", "/api/shutdown"}


def make_handler(connector: Connector, port: int, profile: access.Profile | None = None,
                 devices: access.DeviceStore | None = None):
    hosts = {f"{h}:{port}" for h in LOOPBACK}
    origins = {f"http://{h}" for h in hosts}
    profile = profile or access.Profile()
    remote_hosts = profile.remote_hosts()
    devices = devices or access.DeviceStore(connector.state_dir, connector.now_ms)
    store = connector.lease
    lease_writes = {"/api/lease/claim": store.claim, "/api/lease/heartbeat": store.heartbeat,
                    "/api/lease/update": store.update}
    # what the end of a session shows, asked with ?session_id=: Plantes' round, Envies' reward offer
    by_session = {"/api/plantes/pause": connector.pause, "/api/rewards/offer": connector.reward_offer}

    def refuse(status: int, message: str) -> tuple[int, dict]:
        return status, {"ok": False, **contracts.error(contracts.AUTH_EXPIRED, message)}

    class Handler(BaseHTTPRequestHandler):
        server_version = "focus-connector"
        sys_version = ""

        def log_message(self, fmt, *args):   # quiet: the owner's terminal is not a log
            pass

        caller: tuple[str, str | None] = ("local", None)   # ("local", None) or ("remote", device id or None)
        cookie: str | None = None
        body_read = False   # the request's body was read (_read_json): nothing left to drain before answering

        def _drain(self) -> None:
            """Read and drop a request body not read yet (a refusal, a 404, the shutdown's answer), up to MAX_BODY:
            closing a socket with unread bytes makes Windows reset the connection, and the client loses the answer."""
            if self.body_read:
                return
            self.body_read = True
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return
            if 0 < length <= MAX_BODY:
                self.rfile.read(length)

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self._drain()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if self.cookie:
                self.send_header("Set-Cookie", self.cookie)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, body: dict) -> None:
            self._send(status, json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _allowed(self, path: str, write: bool) -> bool:
            """Who calls, in ``self.caller``; False once a refusal was sent (0x02)."""
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            forwarded = any(self.headers.get(h) for h in access.FORWARDING)
            if host in hosts and not forwarded and (origin is None or origin in origins):
                self.caller = ("local", None)
                return True
            if host not in remote_hosts:
                self._json(*refuse(403, "refused: only this machine's own page, or a paired device through the "
                                        "network profile, may call the connector"))
                return False
            if (origin or (profile.origin if not write else None)) != profile.origin:
                self._json(*refuse(403, "refused: a write from another site than the app's own address"))
                return False
            if path in PC_ONLY:
                self._json(*refuse(403, "refused: only the PC's own page manages the pairing"))
                return False
            found = devices.device(access.token_of(self.headers.get("Cookie")))
            self.caller = ("remote", found[0] if found else None)
            if found is None and path.startswith("/api/") and path not in OPEN_TO_ANY_DEVICE:
                self._json(*refuse(401, "pair this device first: a code from the PC (Appairer un appareil)"))
                return False
            return True

        def _as_device(self, body) -> bool:
            """A remote device acts under its own id only; False once a refusal was sent."""
            if self.caller[0] == "local" or not isinstance(body, dict) or body.get("device_id") == self.caller[1]:
                return True
            self._json(*refuse(403, f"refused: this device is {self.caller[1]}, not {body.get('device_id')!r}"))
            return False

        def _me(self) -> dict:
            if self.caller[0] == "local":
                return {"ok": True, "local": True, "profile": profile.name, "origin": profile.origin or None}
            device_id = self.caller[1]
            name = next((d["name"] for d in devices.list() if d["device_id"] == device_id), None)
            return {"ok": True, "local": False, "paired": device_id is not None, "device_id": device_id,
                    "name": name}

        def _pairing(self, path: str, body) -> None:
            if path == "/api/pair/new":
                self._json(200, {"ok": True, **devices.new_code(), "origin": profile.origin or None})
            elif path == "/api/devices/revoke":
                ok = isinstance(body, dict) and devices.revoke(str(body.get("device_id")))
                self._json(200 if ok else 404, {"ok": bool(ok)})
            elif not isinstance(body, dict) or not isinstance(body.get("code"), str):
                self._json(422, {"ok": False, **contracts.error(contracts.SCHEMA_MISMATCH, "{code, name}")})
            else:
                device_id, token = devices.pair(body["code"], str(body.get("name") or ""))
                if self.caller[0] == "remote":
                    self.cookie = access.cookie_header(token)
                self._json(200, {"ok": True, "device_id": device_id})

        def _read_json(self):
            """The request's JSON body, or None once a refusal was sent (413, or 422 with 0x01)."""
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self._json(413, {"ok": False, **contracts.error(contracts.SCHEMA_MISMATCH, "body too large")})
                return None
            self.body_read = True
            try:
                return json.loads(self.rfile.read(length).decode("utf-8-sig"))
            except (ValueError, UnicodeDecodeError) as exc:
                self._json(422, {"ok": False, **contracts.error(contracts.SCHEMA_MISMATCH, f"not JSON: {exc}")})
                return None

        def _lease_view(self) -> dict:
            view = store.view()
            return {"ok": True, "now_ms": view["now_ms"], "lease": view["lease"]}

        def _events(self) -> None:
            """The lease as Server-Sent Events until the client leaves or the connector stops."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")   # a proxy in front must not hold the stream
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            view = store.view()
            try:
                while True:
                    if view is not None:
                        data = json.dumps({"now_ms": view["now_ms"], "lease": view["lease"]}, ensure_ascii=False)
                        self.wfile.write(f"event: lease\ndata: {data}\n\n".encode())
                        seq = view["seq"]
                    else:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    if store.closed:
                        return
                    view = store.wait(seq, PING_S)
            except OSError:   # the client left
                return

        def do_GET(self):
            url = urlsplit(self.path)
            if not self._allowed(url.path, write=False):
                return
            if url.path in STATIC:
                name, ctype = STATIC[url.path]
                self._send(200, (WEB / name).read_bytes(), ctype)
            elif url.path == "/api/tasks":
                try:
                    since = int((parse_qs(url.query).get("since_ms") or ["0"])[0])
                except ValueError:
                    since = 0
                self._json(*connector.fetch_tasks(since))
            elif url.path.startswith("/api/tasks/"):
                self._json(*connector.task(url.path[len("/api/tasks/"):]))
            elif url.path == "/api/lease":
                self._json(200, self._lease_view())
            elif url.path == "/api/lease/events":
                self._events()
            elif url.path == "/api/health":
                self._json(200, connector.health())
            elif url.path in by_session:
                self._json(*by_session[url.path]((parse_qs(url.query).get("session_id") or [""])[0]))
            elif url.path == "/api/theatre":
                self._json(*connector.theatre_view())
            elif url.path == "/api/me":
                self._json(200, self._me())
            elif url.path == "/api/devices":
                self._json(200, {"ok": True, "devices": devices.list(), "error": devices.error})
            else:
                self._json(404, {"ok": False, "message": "not found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            if not self._allowed(path, write=True):
                return
            if path == "/api/shutdown":   # focus-connector stop (brain down focus): the PC's own call
                self._json(200, {"ok": True, "message": "stopping"})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            pairing = path in ("/api/pair", "/api/pair/new", "/api/devices/revoke")
            if path not in ("/api/outcomes", "/api/rewards/pick") and path not in lease_writes and not pairing:
                self._json(404, {"ok": False, "message": "not found"})
                return
            body = self._read_json()
            if body is None or not self._as_device(body):
                return
            if pairing:
                try:
                    self._pairing(path, body)
                except access.AccessError as exc:
                    self._json(exc.status, {"ok": False, **contracts.error(contracts.AUTH_EXPIRED, str(exc))})
                return
            if path == "/api/outcomes":
                self._json(*connector.apply_outcome(body))
                return
            if path == "/api/rewards/pick":
                self._json(*connector.reward_pick(body))
                return
            if not isinstance(body, dict):
                self._json(422, {"ok": False, **contracts.error(contracts.SCHEMA_MISMATCH, "a JSON object")})
                return
            try:
                lease_now = lease_writes[path](body)
            except lease.BadRequest as exc:
                self._json(422, {"ok": False, **contracts.error(contracts.SCHEMA_MISMATCH, str(exc))})
                return
            except lease.Conflict as exc:
                self._json(409, {**self._lease_view(), "ok": False, "conflict": exc.why, "message": str(exc)})
                return
            self._json(200, {"ok": True, "now_ms": store.now_ms(), "lease": lease_now})

    return Handler


class _Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second process bind a port already listened on (two connectors, or another
    # program, answering the page by turns): a busy port must fail instead.
    allow_reuse_address = os.name != "nt"


def serve(connector: Connector, port: int = 8765, profile: access.Profile | None = None,
          devices: access.DeviceStore | None = None) -> ThreadingHTTPServer:
    """A server bound to 127.0.0.1:``port`` (0: a free port), not yet serving: call ``serve_forever``. A port
    already in use raises OSError. ``profile``: local by default; ``devices``: the state folder's device store."""
    httpd = _Server(("127.0.0.1", port), None)
    httpd.RequestHandlerClass = make_handler(connector, httpd.server_address[1], profile, devices)
    httpd.daemon_threads = True
    return httpd
