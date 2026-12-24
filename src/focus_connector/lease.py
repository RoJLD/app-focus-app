# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""ActiveSessionSync: the one session lease of the focus app, held by one device at a time, and the rule that
counts each instant of focus once.

The lease is the contract's ``ActiveSessionLease`` (ADR-001 v1.1.0). Every write that changes it takes
``revision + 1`` from one counter that never goes back (kept on disk with the lease); a heartbeat, every
:data:`HEARTBEAT_MS`, only moves ``expires_at_ms`` to now + :data:`EXPIRY_MS`. The rules:

- **claim**: start a session, or take over the current one. While another device holds a live lease (running or
  paused, not expired), the claim must name the revision it saw: a takeover is a gesture on a current view, never
  a blind overwrite. A takeover of the same session keeps its timing (``state``, ``ends_at_ms``,
  ``remaining_sec_when_paused``) as the claimant saw it at that revision.
- **heartbeat**: by the holder, at the current revision; else a conflict, which tells the device it lost the lease.
  A holder whose lease expired while nobody claimed it may still renew it.
- **update**: by the holder, at the current revision (compare and set): pause, resume, complete.

**One count per instant** (RISK-03: start on the PC, take over on the phone, airplane mode, no double count). The
store keeps the timeline of grants (which device held the lease, for which session, from when to when) and, for
each outcome counted, the intervals it counted. An outcome's minutes are those of its window
``[started_at_ms, ended_at_ms]`` held by no other device and counted for no earlier outcome, at most its
``actual_min``. A device that lost the lease while offline, or noticed it late, cannot add the minutes another
device held; a replay (the same ``event_id``) counts what it counted the first time.

The store is ``<state>/lease.json`` (``v`` :data:`LEASE_V`), written atomically at each change but heartbeats. A file
of a newer ``v``, or one that cannot be read, is never overwritten: the connector refuses to start
(:class:`LeaseStateError`), since a revision that went back would mislead the devices.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from pathlib import Path

from . import contracts

LEASE_V = 1
LEASE_FILE = "lease.json"
HEARTBEAT_MS = 15_000
EXPIRY_MS = 45_000
KEEP_MS = 30 * 86_400_000      # the grants and counts kept, for outcomes that arrive late
MAX_DEVICE_ID = 100
STATES = ("running", "paused", "completed")


class LeaseStateError(Exception):
    """The lease file is of a newer connector, or cannot be read: it is left as it is."""


class Conflict(Exception):
    """A claim, heartbeat or update the current lease refuses; ``why`` is held, lost or stale."""

    def __init__(self, why: str, message: str):
        super().__init__(message)
        self.why = why


class BadRequest(Exception):
    """A body the lease routes cannot read (HTTP 422, 0x01)."""


def _int_or_none(body: dict, key: str) -> int | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise BadRequest(f"{key}: a whole number of 0 or more, or null")
    return value


def _device(body: dict) -> str:
    device = body.get("device_id")
    if not isinstance(device, str) or not device.strip() or len(device) > MAX_DEVICE_ID:
        raise BadRequest(f"device_id: a non-empty string of {MAX_DEVICE_ID} characters at most")
    return device


def _uuid(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not contracts._UUID.match(value):
        raise BadRequest(f"{key}: a UUID")
    return value.lower()


def _revision(body: dict, required: bool) -> int | None:
    value = body.get("revision")
    if value is None and not required:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise BadRequest("revision: the lease's revision the device last saw (a whole number)")
    return value


def _timing(body: dict, state: str) -> tuple[int | None, int | None]:
    ends, remaining = _int_or_none(body, "ends_at_ms"), _int_or_none(body, "remaining_sec_when_paused")
    if state == "running" and ends is None:
        raise BadRequest("a running lease needs ends_at_ms")
    if state == "paused" and remaining is None:
        raise BadRequest("a paused lease needs remaining_sec_when_paused")
    return ends, remaining


def _subtract(spans: list[list[int]], cut: tuple[int, int]) -> list[list[int]]:
    a, b = cut
    out = []
    for lo, hi in spans:
        if b <= lo or a >= hi:
            out.append([lo, hi])
            continue
        if lo < a:
            out.append([lo, a])
        if b < hi:
            out.append([b, hi])
    return out


class LeaseStore:
    """The lease, its revision counter, the grants' timeline and the counts, in one lock; ``changed`` wakes the
    event streams."""

    def __init__(self, state_dir: Path, now_ms: Callable[[], int]):
        self.path = Path(state_dir) / LEASE_FILE
        self.now_ms = now_ms
        self.changed = threading.Condition()
        self.seq = 0            # bumped at every change, heartbeats included: what the streams wait on
        self.closed = False
        self.revision = 0
        self.lease: dict | None = None
        self.grants: list[dict] = []
        self.counted: dict[str, dict] = {}
        self._extra: dict = {}  # keys of the file this version does not know, kept as written
        self._load()

    # --- the file ---

    def _read(self) -> dict | None:
        """The file's object (None when there is no file yet); LeaseStateError when it cannot be read."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise LeaseStateError(f"{self.path}: {exc.strerror or exc}; left as it is") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            data = str(exc)
        if not isinstance(data, dict):
            why = data if isinstance(data, str) else "not an object"
            raise LeaseStateError(f"{self.path} cannot be read ({why}); it is left as it is: move it aside to start a "
                                  "new lease (the devices then take the server's)")
        v = data.get("v")
        if not isinstance(v, int) or v > LEASE_V:
            raise LeaseStateError(f"{self.path} is v {v}, not one this connector reads (v {LEASE_V}): move it aside "
                                  "or use a newer connector")
        return data

    def _load(self) -> None:
        data = self._read()
        if data is None:
            return
        try:
            self.revision = int(data.get("revision") or 0)
            lease = data.get("lease")
            self.lease = lease if isinstance(lease, dict) else None
            self.grants = [g for g in data.get("grants") or [] if isinstance(g, dict)]
            self.counted = {str(k): c for k, c in (data.get("counted") or {}).items() if isinstance(c, dict)}
        except (TypeError, ValueError, AttributeError) as exc:
            raise LeaseStateError(f"{self.path}: a wrong shape ({exc}); left as it is") from exc
        self._extra = {k: v for k, v in data.items() if k not in ("v", "revision", "lease", "grants", "counted")}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = {**self._extra, "v": LEASE_V, "revision": self.revision, "lease": self.lease, "grants": self.grants,
                "counted": self.counted}
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(body, ensure_ascii=False, indent=1) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def _changed(self, persist: bool = True) -> None:
        if persist:
            self._save()
        self.seq += 1
        self.changed.notify_all()

    # --- reading ---

    def view(self) -> dict:
        """``{now_ms, lease, seq}``: what the routes answer and the streams send."""
        with self.changed:
            return {"now_ms": self.now_ms(), "lease": dict(self.lease) if self.lease else None, "seq": self.seq}

    def wait(self, seq: int, timeout: float) -> dict | None:
        """The view once ``seq`` moved past the one given, or None after ``timeout`` seconds (or once closed)."""
        with self.changed:
            self.changed.wait_for(lambda: self.seq != seq or self.closed, timeout)
            if self.closed or self.seq == seq:
                return None
            return {"now_ms": self.now_ms(), "lease": dict(self.lease) if self.lease else None, "seq": self.seq}

    def close(self) -> None:
        with self.changed:
            self.closed = True
            self.changed.notify_all()

    def summary(self) -> dict:
        with self.changed:
            lease, now = self.lease, self.now_ms()
            return {"revision": self.revision, "state": lease["state"] if lease else None,
                    "holder": lease["holder_device_id"] if lease else None,
                    "expired": bool(lease) and lease["expires_at_ms"] < now, "outcomes_counted": len(self.counted)}

    # --- writing ---

    def _live_elsewhere(self, device: str, now: int) -> bool:
        cur = self.lease
        return bool(cur) and cur["state"] != "completed" and cur["holder_device_id"] != device \
            and cur["expires_at_ms"] >= now

    def _grant(self, lease: dict, now: int) -> None:
        open_ = self.grants[-1] if self.grants and self.grants[-1].get("to_ms") is None else None
        if open_ and open_["device_id"] == lease["holder_device_id"] and open_["session_id"] == lease["session_id"]:
            return
        if open_:
            open_["to_ms"] = now
        self.grants.append({"session_id": lease["session_id"], "task_id": lease["task_id"],
                            "device_id": lease["holder_device_id"], "from_ms": now, "to_ms": None})

    def _close_grant(self, now: int) -> None:
        if self.grants and self.grants[-1].get("to_ms") is None:
            self.grants[-1]["to_ms"] = now

    def _set(self, lease: dict) -> dict:
        errors = contracts.validate(lease, contracts.LEASE)
        if errors:
            raise BadRequest("; ".join(errors[:3]))
        self.revision = lease["revision"]
        self.lease = lease
        return dict(lease)

    def claim(self, body: dict) -> dict:
        """Start a session or take over the current one; the new lease. Raises Conflict or BadRequest."""
        device, session, task = _device(body), _uuid(body, "session_id"), _uuid(body, "task_id")
        seen = _revision(body, required=False)
        with self.changed:
            now, cur = self.now_ms(), self.lease
            if self._live_elsewhere(device, now) and seen != cur["revision"]:
                raise Conflict("held", f"{cur['holder_device_id']} holds the lease (revision {cur['revision']}): "
                                       "take it over from a view of that revision")
            if cur is not None and cur["session_id"] == session and cur["state"] == "completed":
                raise Conflict("stale", "this session is completed: claim a new session_id")
            same = cur is not None and cur["session_id"] == session
            if same:
                if cur["task_id"] != task:
                    raise BadRequest("this session_id belongs to another task_id")
                state, ends, remaining = cur["state"], cur.get("ends_at_ms"), cur.get("remaining_sec_when_paused")
            else:
                state = body.get("state", "paused")
                if state not in ("running", "paused"):
                    raise BadRequest("state: running or paused for a new session")
                ends, remaining = _timing(body, state)
            lease = {"schema_version": contracts.SCHEMA_VERSION, "session_id": session, "task_id": task,
                     "holder_device_id": device, "state": state,
                     "ends_at_ms": ends if state == "running" else None,
                     "remaining_sec_when_paused": remaining if state == "paused" else None,
                     "expires_at_ms": now + EXPIRY_MS, "revision": self.revision + 1}
            out = self._set(lease)
            self._grant(lease, now)
            self._changed()
            return out

    def _held(self, body: dict) -> tuple[str, str, int, dict, int]:
        device, session = _device(body), _uuid(body, "session_id")
        seen = _revision(body, required=True)
        now, cur = self.now_ms(), self.lease
        if cur is None or cur["holder_device_id"] != device or cur["session_id"] != session:
            raise Conflict("lost", "this device does not hold this session's lease"
                           + (f" ({cur['holder_device_id']} does, revision {cur['revision']})" if cur else ""))
        if seen != cur["revision"]:
            raise Conflict("stale", f"the lease is at revision {cur['revision']}, not {seen}")
        return device, session, seen, cur, now

    def heartbeat(self, body: dict) -> dict:
        """The holder's heartbeat: the lease's expiry moved to now + 45 s; no new revision."""
        with self.changed:
            _, _, _, cur, now = self._held(body)
            if cur["state"] == "completed":
                raise Conflict("stale", "the session is completed: nothing to keep alive")
            cur["expires_at_ms"] = now + EXPIRY_MS
            self._changed(persist=False)
            return dict(cur)

    def update(self, body: dict) -> dict:
        """The holder's change of state (running, paused, completed), at the current revision."""
        state = body.get("state")
        if state not in STATES:
            raise BadRequest("state: running, paused or completed")
        ends, remaining = _timing(body, state)
        with self.changed:
            _, _, _, cur, now = self._held(body)
            if cur["state"] == "completed":
                raise Conflict("stale", "the session is completed: claim a new one")
            lease = {**cur, "state": state, "ends_at_ms": ends if state == "running" else None,
                     "remaining_sec_when_paused": remaining if state != "running" else None,
                     "expires_at_ms": now + EXPIRY_MS, "revision": self.revision + 1}
            out = self._set(lease)
            if state == "completed":
                self._close_grant(now)
            self._changed()
            return out

    # --- counting ---

    def count(self, event: dict) -> dict:
        """The minutes a valid ``SessionOutcomeEvent`` counts: ``{minutes, claimed, trimmed_ms, replay}``. Recorded
        (and saved) before the ledger is written, so a retry of the same event counts the same."""
        with self.changed:
            done = self.counted.get(event["event_id"])
            if done is not None:
                return {"minutes": done["minutes"], "claimed": done["claimed"], "trimmed_ms": done["trimmed_ms"],
                        "replay": True}
            start, end = event["started_at_ms"], event["ended_at_ms"]
            free = [[start, end]] if end > start else []
            for g in self.grants:
                if g["device_id"] != event["device_id"]:
                    free = _subtract(free, (g["from_ms"], g["to_ms"] if g.get("to_ms") is not None else end))
            for c in self.counted.values():
                for lo, hi in c.get("spans") or []:
                    free = _subtract(free, (lo, hi))
            free_ms = sum(hi - lo for lo, hi in free)
            claimed = event["actual_min"]
            minutes = min(claimed, (free_ms + 30_000) // 60_000)
            now = self.now_ms()
            self.counted[event["event_id"]] = {"at_ms": now, "minutes": minutes, "claimed": claimed,
                                               "trimmed_ms": max(0, end - start - free_ms), "spans": free}
            self._prune(now)
            self._changed()
            return {"minutes": minutes, "claimed": claimed, "trimmed_ms": max(0, end - start - free_ms),
                    "replay": False}

    def _prune(self, now: int) -> None:
        cutoff = now - KEEP_MS
        self.grants = [g for g in self.grants if g.get("to_ms") is None or g["to_ms"] >= cutoff]
        self.counted = {k: c for k, c in self.counted.items() if c.get("at_ms", 0) >= cutoff}
