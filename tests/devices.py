"""Two (or more) simulated devices of the focus app for the tests: each speaks ActiveSessionSync and applyOutcome over
HTTP as the PWA does, on a virtual clock the test moves, and can lose the network (airplane mode).

A device keeps its own view of the lease, the start of its running segment and an outbox of ``SessionOutcomeEvent``:
one event per segment it ran (paused, completed, or cut when it learns another device took the session over), sent
in order once it is online, each leaving the outbox once acknowledged.
"""

from __future__ import annotations

import http.client
import json
import uuid

MIN = 60_000


class Offline(Exception):
    pass


class Clock:
    """The virtual clock shared by the connector and the devices, in ms."""

    def __init__(self, start_ms: int):
        self.ms = start_ms

    def __call__(self) -> int:
        return self.ms

    def advance(self, ms: int) -> int:
        self.ms += ms
        return self.ms


class Device:
    def __init__(self, name: str, port: int, clock: Clock, headers: dict | None = None):
        self.name, self.port, self.clock = name, port, clock
        self.headers = dict(headers or {})
        self.online = True
        self.lease: dict | None = None      # the last lease this device saw
        self.holding = False
        self.segment_start: int | None = None
        self.outbox: list[dict] = []
        self.pending_update: dict | None = None
        self.revisions: list[int] = []      # every revision this device saw, in order
        self.answers: list[dict] = []       # applyOutcome's answers

    # --- the wire ---

    def call(self, method: str, path: str, body=None) -> tuple[int, dict]:
        if not self.online:
            raise Offline(self.name)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = None if body is None else json.dumps(body).encode("utf-8")
        c.request(method, path, body=data, headers={"Content-Type": "application/json", **self.headers})
        r = c.getresponse()
        out = json.loads(r.read() or b"{}")
        c.close()
        if out.get("lease"):
            self._saw(out["lease"])
        return r.status, out

    def _saw(self, lease: dict) -> None:
        self.lease = lease
        if not self.revisions or self.revisions[-1] != lease["revision"]:
            self.revisions.append(lease["revision"])

    # --- a session ---

    def start(self, task_id: str, minutes: int) -> dict:
        now = self.clock()
        status, body = self.call("POST", "/api/lease/claim", {
            "device_id": self.name, "session_id": str(uuid.uuid4()), "task_id": task_id, "state": "running",
            "ends_at_ms": now + minutes * MIN, "revision": self.lease["revision"] if self.lease else None})
        assert status == 200, body
        self.holding, self.segment_start = True, now
        return body["lease"]

    def take_over(self) -> tuple[int, dict]:
        """« Reprendre ici »: the session as this device last saw it."""
        _, view = self.call("GET", "/api/lease")
        cur = view["lease"]
        status, body = self.call("POST", "/api/lease/claim", {
            "device_id": self.name, "session_id": cur["session_id"], "task_id": cur["task_id"],
            "revision": cur["revision"]})
        if status == 200:
            self.holding = True
            self.segment_start = self.clock() if body["lease"]["state"] == "running" else None
        return status, body

    def tick(self) -> None:
        """A heartbeat when it holds the lease; learning it lost it cuts its running segment there."""
        if not self.holding or self.lease["state"] == "completed":
            return
        try:
            status, _ = self.call("POST", "/api/lease/heartbeat", {
                "device_id": self.name, "session_id": self.lease["session_id"], "revision": self.lease["revision"]})
        except Offline:
            return   # it keeps its timer running: the session goes on offline
        if status == 409:
            self._lost()

    def _lost(self) -> None:
        if self.segment_start is not None:
            self._segment("paused")
        self.holding = False
        self.flush()

    def _segment(self, outcome: str) -> None:
        now = self.clock()
        start = self.segment_start if self.segment_start is not None else now
        self.segment_start = None
        self.outbox.append({
            "schema_version": "1.1.0", "event_id": str(uuid.uuid4()), "session_id": self.lease["session_id"],
            "task_id": self.lease["task_id"],
            "device_id": self.name, "started_at_ms": start, "ended_at_ms": now,
            "actual_min": round((now - start) / MIN), "outcome": outcome, "post_energy": 3, "card_results": []})

    def complete(self) -> None:
        """The end of the session on this device: its last segment, then the lease marked completed (later, when
        it is offline)."""
        self._segment("completed")
        self.pending_update = {"device_id": self.name, "session_id": self.lease["session_id"],
                               "revision": self.lease["revision"], "state": "completed", "ends_at_ms": None,
                               "remaining_sec_when_paused": 0}
        self.sync()

    def go_offline(self) -> None:
        self.online = False

    def come_back(self) -> None:
        self.online = True
        self.sync()

    def sync(self) -> None:
        """What waits for the network: the lease's last change, then the outbox."""
        if not self.online:
            return
        if self.pending_update is not None:
            status, _ = self.call("POST", "/api/lease/update", self.pending_update)
            self.pending_update = None
            self.holding = False
            assert status in (200, 409)
        self.flush()

    def flush(self) -> None:
        while self.outbox and self.online:
            status, body = self.call("POST", "/api/outcomes", self.outbox[0])
            if status != 200:
                return
            self.answers.append(body)
            self.outbox.pop(0)
