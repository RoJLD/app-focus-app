# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The Brain connector: ``fetchTasks(since_ms)`` and ``applyOutcome(event)`` of ADR-001, over a queue snapshot.

The engine's queue export takes about 20 s and ``fetchTasks`` must answer within 3 s, so the connector answers from
a **snapshot**: the last tasks mapped from ``brain queue --all --json``, refreshed in the background every
``refresh_s`` seconds and soon after each outcome recorded, kept on disk (``snapshot.json`` in the state folder) so
that a restart answers at once. A failed refresh keeps the previous snapshot and says why (``warning``).

``applyOutcome`` validates the event against the contract, then hands it to ``brain focus record``, which records
it once by ``event_id``: a replay answers 0x04 DUPLICATE_EVENT_IGNORED and appends nothing. An outcome recorded is
then announced on the hub's bus as ``hub/focus/session_fin`` (:mod:`.bus`, off without ``HUB_BUS_URL``); the round Plantes
proposes for the break after it (``hub/plantes/pause``) is kept by session for the PWA (:mod:`.plantes`), and three
entries of Envies' reward pool (``hub/envies/etat/recompenses``) are offered after it, the owner's pick published as
``hub/focus/recompense_choisie`` (:mod:`.rewards`). The two theatre apps' agendas, moved sessions and texts to learn
are read there too (:mod:`.theatre`): the next session on the page, one task per show. The engine's ledger is
the idempotency registry (FA-5); the connector keeps only the ``task_id -> external_ref`` map of the tasks it has
served, so an outcome for a task that has left the queue since still reaches its item. An outcome for a task it never
served is recorded all the same (the minutes are the owner's) and answered with 0x05 BACKLINK_NOT_FOUND.

The Academy's decks (:mod:`.academy`, the state folder's ``academy/``) add one task per deck with cards due today,
built at each fetch (they are local files); an outcome for a deck's task is first scheduled in the deck (once per
``event_id``), then recorded in the ledger like any other.

The session lease (:mod:`.lease`, ActiveSessionSync) lives here too: one device holds the session at a time, and an
outcome's minutes are those its device held, counted once (RISK-03); the ledger line keeps ``minutes_claimed`` when
the device claimed more.

Every answer is ``(http status, body)``; the body carries ``ok`` and, on a refusal or a notice, ``code``, ``name``
and ``message`` (contracts.error).
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from . import academy, contracts, engine, lease, mapping, plantes, rewards, theatre
from .bus import Bus

SNAPSHOT_V = 1
SNAPSHOT = "snapshot.json"
REFRESH_S = 300.0
AFTER_OUTCOME_S = 5.0   # a refresh soon after an outcome, debounced
ACADEMY_S = 10.0        # the decks' files and sources checked for a change


class StateTooNew(Exception):
    """The state folder holds a snapshot of a newer connector: never overwritten."""


def _now_ms() -> int:
    return int(time.time() * 1000)


class Connector:
    def __init__(self, brain: list[str], state_dir: Path, *, root: str = "", fallback_base: str = "",
                 refresh_s: float = REFRESH_S, now_ms: Callable[[], int] = _now_ms, tz=None, bus: Bus | None = None,
                 plantes_url: str = ""):
        self.brain, self.root = list(brain), root
        self.bus = bus if bus is not None else Bus()   # off unless given: serve passes Bus.from_env()
        self.rounds = plantes.Rounds(now_ms)   # Plantes' round for the break, read on the bus (listen_to_plantes)
        self.pool = rewards.Pool()             # Envies' reward pool, read on the bus (listen_to_envies)
        self.theatre = theatre.Theatre(now_ms, tz, theatre.load_apps(state_dir))   # listen_to_theatre
        self.plantes_url = plantes_url
        self.state_dir = Path(state_dir)
        self.fallback_base = fallback_base or "http://127.0.0.1:8765"
        self.refresh_s, self.now_ms = refresh_s, now_ms
        self._lock = threading.Lock()
        self._refreshing = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.tasks: list[dict] = []
        self.updated_at_ms = 0
        self.refs: dict[str, str] = {}
        self.warning: dict | None = None
        self.academy = academy.Library(self.state_dir / academy.FOLDER, now_ms, tz)
        self.academy.refresh()   # the decks read once before serving; then in the background (start)
        self.lease = lease.LeaseStore(self.state_dir, now_ms)   # ActiveSessionSync and the count of each instant
        self._load()

    # --- the snapshot on disk ---

    def _path(self) -> Path:
        return self.state_dir / SNAPSHOT

    def _load(self) -> None:
        try:
            data = json.loads(self._path().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            return   # a cache: unreadable means rebuilt by the next refresh
        if not isinstance(data, dict):
            return
        v = data.get("v")
        if isinstance(v, int) and v > SNAPSHOT_V:
            raise StateTooNew(f"{self._path()} is v {v}, newer than this connector (v {SNAPSHOT_V}): "
                              "move it aside or use a newer connector")
        if v != SNAPSHOT_V:
            return
        tasks, refs = data.get("tasks"), data.get("refs")
        if isinstance(tasks, list) and isinstance(refs, dict):
            self.tasks, self.refs = tasks, {str(k): str(r) for k, r in refs.items()}
            self.updated_at_ms = int(data.get("updated_at_ms") or 0)

    def _save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        body = json.dumps({"v": SNAPSHOT_V, "updated_at_ms": self.updated_at_ms, "tasks": self.tasks,
                           "refs": self.refs}, ensure_ascii=False, indent=1)
        tmp = self._path().with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path())

    # --- refresh ---

    def refresh(self) -> bool:
        """Build a new snapshot from the engine now (one at a time); False, with ``warning`` set, when it failed."""
        with self._refreshing:
            try:
                docs = engine.queue(self.brain, self.root)
                now = self.now_ms()
                tasks = mapping.tasks(docs, now, self.fallback_base)
                bad = [e for t in tasks for e in contracts.validate(t, contracts.TASK)]
                if bad:
                    raise engine.SchemaMismatch("a mapped task breaks the contract: " + "; ".join(bad[:3]))
            except engine.SchemaMismatch as exc:
                self._fail(contracts.SCHEMA_MISMATCH, str(exc))
                return False
            except engine.EngineError as exc:
                self._fail(contracts.SOURCE_UNREACHABLE, str(exc))
                return False
            with self._lock:
                self.tasks, self.updated_at_ms, self.warning = tasks, now, None
                self.refs.update({t["task_id"]: t["external_ref"] for t in tasks})
                try:
                    self._save()
                except OSError as exc:
                    self.warning = contracts.error(contracts.SOURCE_UNREACHABLE,
                                                   f"snapshot not saved: {exc.strerror or exc}")
            return True

    def _fail(self, code: int, message: str) -> None:
        with self._lock:
            self.warning = contracts.error(code, message)

    def start(self) -> None:
        """Refresh in the background: now, then every ``refresh_s`` seconds or when an outcome asks for it; and read
        Plantes' round for the break, Envies' reward pool and the theatre apps on the bus."""
        if self._thread is not None:
            return
        self.listen_to_plantes()
        self.listen_to_envies()
        self.listen_to_theatre()

        def loop():
            while not self._stop.is_set():
                self.refresh()
                self._wake.wait(self.refresh_s)
                if self._wake.is_set() and not self._stop.is_set():
                    self._stop.wait(AFTER_OUTCOME_S)   # debounce a burst of outcomes
                self._wake.clear()

        def decks():
            while not self._stop.wait(ACADEMY_S):
                self.academy.refresh()

        self._thread = threading.Thread(target=loop, name="focus-connector-refresh", daemon=True)
        self._thread.start()
        threading.Thread(target=decks, name="focus-connector-academy", daemon=True).start()

    def listen_to_plantes(self, **reader_kw) -> bool:
        """Read ``hub/plantes/pause`` on the bus into :attr:`rounds`; False when the bus is off."""
        if self.bus.reading(plantes.TOPIC) is not None:
            return True
        return self.bus.listen(plantes.TOPIC, self.rounds.receive, **reader_kw)

    def pause(self, session_id: str) -> tuple[int, dict]:
        """The break's round for ``session_id``: ``round`` (null when none came: no plant due, the bus off, Plantes
        away), ``reading`` (whether the connector reads Plantes' topic; ``why`` not, or why not connected) and
        Plantes' page (``plantes_url``, null unless serve was given one)."""
        if not isinstance(session_id, str) or not session_id:
            return 422, {"ok": False, **contracts.error(contracts.SCHEMA_MISMATCH, "session_id is required")}
        reading, why = self._reading(plantes.TOPIC)
        return 200, {"ok": True, "session_id": session_id, "round": self.rounds.get(session_id),
                     "reading": reading, "why": why, "plantes_url": self.plantes_url or None}

    def _reading(self, topic: str) -> tuple[bool, str]:
        """Whether the connector reads ``topic``, and why it does not or is not connected ("" when it is)."""
        reader = self.bus.reading(topic)
        if not self.bus.enabled:
            return False, self.bus.why
        if reader is None:
            return False, f"{topic} is not read"
        st = reader.status()
        return True, "" if st["connected"] else (st["last_error"] or "connecting to the broker")

    def listen_to_envies(self, **reader_kw) -> bool:
        """Read Envies' retained pool ``hub/envies/etat/recompenses`` into :attr:`pool`; False when the bus is off."""
        if self.bus.reading(rewards.TOPIC) is not None:
            return True
        return self.bus.listen(rewards.TOPIC, self.pool.receive, **reader_kw)

    def listen_to_theatre(self, **reader_kw) -> bool:
        """Read the theatre apps' topics into :attr:`theatre`; False when the bus is off or no app is named."""
        topics = self.theatre.apps.topics
        return bool(topics) and all([
            self.bus.reading(topic) is not None or self.bus.listen(topic, self.theatre.receive, **reader_kw)
            for topic in topics])

    def theatre_view(self) -> tuple[int, dict]:
        """The next session the theatre apps announced (``next``, null when none) and the moves to show once each
        (``moves``), with the server's ``now_ms``; null and [] with the bus off or without these apps."""
        coming = self.theatre.upcoming()
        return 200, {"ok": True, "now_ms": self.now_ms(), "next": coming[0] if coming else None,
                     "moves": self.theatre.moves(), "reading": self.bus.enabled and bool(self.theatre.apps.topics)}

    def reward_offer(self, session_id: str) -> tuple[int, dict]:
        """The reward offered after ``session_id``: ``offer``, up to three entries of Envies' pool (none with the bus
        off or an empty pool), ``picked`` (the entry id the owner picked, or null), ``reading`` and ``why``."""
        if not isinstance(session_id, str) or not session_id:
            return 422, {"ok": False, **contracts.error(contracts.SCHEMA_MISMATCH, "session_id is required")}
        reading, why = self._reading(rewards.TOPIC)
        pick = self.pool.picked(session_id)
        return 200, {"ok": True, "session_id": session_id, "offer": self.pool.offer(session_id) if reading else [],
                     "picked": pick["entryId"] if pick else None, "reading": reading, "why": why}

    def reward_pick(self, body) -> tuple[int, dict]:
        """The owner's pick after a session, ``{session_id, entry_id, event_id}``: published once on
        ``hub/focus/recompense_choisie`` (queued while the broker is away). The same ``event_id`` again answers the
        first pick (0x04); another pick for the session is refused (409); an entry not offered there too (409, 0x05)."""
        fields = ("session_id", "entry_id", "event_id")
        if not isinstance(body, dict) or not all(isinstance(body.get(k), str) and body[k] for k in fields):
            return 422, {"ok": False, **contracts.error(contracts.SCHEMA_MISMATCH,
                                                        "{session_id, entry_id, event_id}, each a non-empty string")}
        session_id, entry_id, event_id = (body[k] for k in fields)
        if not self.bus.enabled:
            return 503, {"ok": False, **contracts.error(contracts.SOURCE_UNREACHABLE,
                                                        f"the hub's bus is off: {self.bus.why}")}
        first = self.pool.picked(session_id)
        if first is None and self.pool.offered(session_id, entry_id) is None:
            return 409, {"ok": False, **contracts.error(contracts.BACKLINK_NOT_FOUND,
                                                        f"{entry_id} was not offered after this session")}
        new, pick = self.pool.record(session_id, entry_id, event_id)
        if not new:
            if pick["eventId"] != event_id:
                return 409, {"ok": False, "picked": pick["entryId"], "message": "a reward was picked already"}
            return 200, {"ok": True, "status": "duplicate", "picked": pick["entryId"],
                         **contracts.error(contracts.DUPLICATE_EVENT_IGNORED, "already published: nothing sent")}
        self.bus.publish(rewards.PICK_TOPIC, rewards.pick_message(entry_id, session_id, event_id, self.now_ms()))
        return 200, {"ok": True, "status": "published", "picked": entry_id}

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self.lease.close()
        self.bus.stop()

    # --- fetchTasks ---

    def fetch_tasks(self, since_ms: int = 0) -> tuple[int, dict]:
        """The snapshot's tasks, the decks' and the theatre texts'; ``unchanged`` (and no tasks) when none is newer than
        ``since_ms``. ``warning``: the first of ``warnings`` (the Brain's, then one per deck that cannot serve)."""
        with self._lock:
            tasks, at, warning = list(self.tasks), self.updated_at_ms, self.warning
        cards, deck_warnings = self.academy.tasks(self.fallback_base, refresh=False)
        texts = self._theatre_tasks()
        if not at:
            warning = warning or contracts.error(contracts.SOURCE_UNREACHABLE,
                                                 "the first snapshot of the Brain's queue is being built; try again")
            if not cards and not self.theatre.updated_at_ms():   # the notebook's last word may be: all learnt
                return 503, {"ok": False, **warning}
        warnings = ([warning] if warning else []) + deck_warnings
        newest = max(at, self.academy.updated_at_ms if self.academy.decks else 0, self.theatre.updated_at_ms())
        unchanged = since_ms >= newest
        body = {"ok": True, "updated_at_ms": newest, "unchanged": unchanged,
                "tasks": [] if unchanged else tasks + cards + texts,
                "warning": warnings[0] if warnings else None,
                "warnings": warnings}
        return 200, body

    def _theatre_tasks(self) -> list[dict]:
        """The texts' tasks, their refs kept: an outcome sent once the text is learnt still names it."""
        texts = self.theatre.tasks(self.fallback_base)
        with self._lock:
            self.refs.update({t["task_id"]: t["external_ref"] for t in texts})
        return texts

    def task(self, tid: str) -> tuple[int, dict]:
        with self._lock:
            found = next((t for t in self.tasks if t["task_id"] == tid), None)
        if found is None:
            found = next((t for t in self.academy.tasks(self.fallback_base, refresh=False)[0] + self._theatre_tasks()
                          if t["task_id"] == tid), None)
        if found is None:
            return 404, {"ok": False, **contracts.error(contracts.BACKLINK_NOT_FOUND,
                                                        f"no task {tid} in the current snapshot")}
        return 200, {"ok": True, "task": found}

    # --- applyOutcome ---

    def apply_outcome(self, event) -> tuple[int, dict]:
        errors = contracts.validate(event, contracts.EVENT)
        if errors:
            return 422, {"ok": False, **contracts.error(contracts.SCHEMA_MISMATCH, "; ".join(errors[:5]))}
        deck_id, scheduled = self.academy.owner(event["task_id"]), None
        if deck_id is not None:
            # The deck first: a replay finds the event in the deck's own list, then the ledger dedupes the minutes.
            try:
                scheduled = self.academy.apply(deck_id, event)
            except (academy.DeckError, academy.SourceError) as exc:
                return 503, {"ok": False, **contracts.error(
                    contracts.SOURCE_UNREACHABLE, f"deck {deck_id} not scheduled, the event waits: {exc}")}
            except OSError as exc:
                return 503, {"ok": False, **contracts.error(
                    contracts.SOURCE_UNREACHABLE,
                    f"deck {deck_id} not written, the event waits: {exc.strerror or exc}")}
            ref = academy.external_ref(deck_id)
        else:
            with self._lock:
                ref = self.refs.get(event["task_id"])
        # One count per instant (lease.py): the minutes another device held, or an earlier outcome counted, are
        # left out; counted before the ledger, so the retry of an outcome the engine did not take counts the same.
        counted = self.lease.count(event)
        recorded = event if counted["minutes"] == event["actual_min"] else {**event, "actual_min": counted["minutes"]}
        line = mapping.ledger_line(recorded, ref)
        if counted["minutes"] != counted["claimed"]:
            line["minutes_claimed"] = counted["claimed"]
        try:
            answer = engine.record(self.brain, line)
        except engine.EngineError as exc:
            return 503, {"ok": False, **contracts.error(contracts.SOURCE_UNREACHABLE, str(exc))}
        body = {"ok": True, "event_id": event["event_id"], "status": answer["status"], "external_ref": ref,
                "minutes": counted["minutes"]}
        if counted["minutes"] != counted["claimed"]:
            body["minutes_claimed"] = counted["claimed"]
        if scheduled is not None:
            body["academy"] = scheduled
        if answer["status"] == "duplicate":
            body.update(contracts.error(contracts.DUPLICATE_EVENT_IGNORED,
                                        "already recorded: nothing appended"))
        elif ref is None:
            body.update(contracts.error(contracts.BACKLINK_NOT_FOUND,
                                        "recorded without its item: the connector never served this task_id"))
        if answer["status"] == "recorded":
            self._wake.set()
            # the hub's bus, once the ledger holds the outcome: a replay (duplicate) sends nothing again, nor does an
            # energy chosen once the session is over (no time, no card): that session has already been announced
            if event["ended_at_ms"] > event["started_at_ms"] or event["card_results"] or event["outcome"] != "paused":
                self.bus.publish_session_fin(recorded)
        return 200, body

    def health(self) -> dict:
        with self._lock:
            body = {"ok": True, "updated_at_ms": self.updated_at_ms, "tasks": len(self.tasks),
                    "warning": self.warning}
        body["decks"] = self.academy.summaries()
        body["bus"] = self.bus.status()
        body["rewards"] = self.pool.summary()
        body["theatre"] = self.theatre.summary()
        body["lease"] = self.lease.summary()
        return body
