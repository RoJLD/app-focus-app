# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The Academy deck: the owner's revision cards as one focus task per deck, and the review scheduler kept with the
deck (slice 2).

**Who schedules.** The Academy does (« l'Academy reste maître de l'algorithme de répétition espacée »). Until the
Academy has a realisation of its own, the deck file below *is* the Academy: the scheduler lives beside it, in this
module, and the app never schedules; it only shows the cards it is served and sends back a rating per card
(``card_results`` of the ``SessionOutcomeEvent``). A deck and its scheduler move together.

**The cards' source** is read only, re-read when it changes on disk, and never written: a workbook of multiple-choice
questions (``xlsx-mcq``, :mod:`.xlsx`), or the flashcards of one or more Academy courses (``academy-course``,
:mod:`.courses`).

**The deck file** (``<state>/academy/<deck_id>.json``, ``v`` 1, :data:`DECK_V`) holds the deck's settings and each
reviewed card's schedule, keyed by card id; a card it does not hold is new. Every write is atomic (a temporary file,
flushed, then renamed over the deck) and first keeps the previous deck as ``<deck_id>.json.bak``. A deck file this
module cannot read (broken JSON, a wrong shape, a newer ``v``) is never rewritten nor reset: the deck serves no task
and an outcome for it is refused with 0x03, so that it waits in the app's outbox until the owner repairs the file or
restores the ``.bak``. A key it does not know is kept as it was.

**The scheduler** is a Leitner system of five boxes, reviewed after 1, 2, 4, 8 and 16 days (:data:`BOX_DAYS`). A
rating of 1 (to review again) sends the card back to box 1, 2 (hard) keeps it in its box (box 1 for a new card), 3
(right) moves it one box up and 4 (easy) two, at most to box 5. When the deck has a deadline (an exam), no review is
set after the day before it. Each day a session takes the cards due, the most overdue first, then new cards in the
source's order up to ``new_per_day`` cards first reviewed that day, at most ``session_cards`` cards in all. A card
whose question changed in the source since its last review is new again.

**Idempotency.** The deck remembers the ``event_id`` of every outcome it has applied, in the same atomic write, so a
replay changes nothing (the engine's ledger dedupes the minutes the same way, FA-5).

**The task** (FA-2): ``external_ref`` ``academy:<deck_id>``, ``task_id`` its UUIDv5 in the same frozen namespace as
the Brain's tasks, ``task_type`` memorization, the cards under ``academy_deck``; ``source_priority`` 50, rising by 2
a day over the last 25 days before the deck's deadline (100 on the day itself).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import shutil
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import contracts, courses, mapping, xlsx

DECK_V = 1
FOLDER = "academy"
BOX_DAYS = {1: 1, 2: 2, 3: 4, 4: 8, 5: 16}
TOP_BOX = 5
NEW_PER_DAY = 20
SESSION_CARDS = 20
SECONDS_PER_CARD = 45
BASE_PRIORITY = 50
DEADLINE_RAMP_DAYS = 25
DECK_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
XLSX, COURSE = "xlsx-mcq", "academy-course"


class DeckError(Exception):
    """A deck file this module does not read: never rewritten, never reset."""


class DeckTooNew(DeckError):
    pass


class SourceError(Exception):
    """The deck's source cannot be read now (moved, not synced, not a workbook)."""


def external_ref(deck_id: str) -> str:
    return f"academy:{deck_id}"


def task_id(deck_id: str) -> str:
    return mapping.task_id(external_ref(deck_id))


def parse_date(text) -> dt.date | None:
    try:
        return dt.date.fromisoformat(text) if isinstance(text, str) else None
    except ValueError:
        return None


def _whole(value, low: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= low


# --- the deck file ---

def _source_ok(src) -> bool:
    if not isinstance(src, dict):
        return False
    if src.get("kind") == COURSE:
        paths = src.get("paths")
        return isinstance(paths, list) and bool(paths) and all(isinstance(p, str) for p in paths)
    return src.get("kind") == XLSX and isinstance(src.get("path"), str)


def source_key(src: dict) -> tuple:
    """What changes when the source changes on disk (OSError when it is gone)."""
    if src["kind"] == COURSE:
        return courses.key(src["paths"])
    st = Path(src["path"]).stat()
    return (src["path"], src.get("sheet"), st.st_mtime_ns, st.st_size)


def read_source(src: dict) -> xlsx.Read:
    """The source's cards, or SourceError saying why they cannot be read."""
    try:
        return courses.read(src["paths"]) if src["kind"] == COURSE else xlsx.read_mcq(Path(src["path"]), src.get("sheet"))
    except (xlsx.WorkbookError, courses.CourseError) as exc:
        raise SourceError(str(exc)) from exc


# Each key of a deck and what it must be (an optional key may be absent; unknown keys are kept, never checked).
_DECK_KEYS = {
    "deck_id": lambda d: isinstance(d.get("deck_id"), str) and bool(DECK_ID.match(d["deck_id"])),
    "source": lambda d: _source_ok(d.get("source")),
    "cards": lambda d: isinstance(d.get("cards"), dict) and all(isinstance(c, dict) for c in d["cards"].values()),
    "applied": lambda d: isinstance(d.get("applied"), dict),
    "new_per_day": lambda d: "new_per_day" not in d or _whole(d["new_per_day"], 0),
    "session_cards": lambda d: "session_cards" not in d or _whole(d["session_cards"], 1),
    "deadline_iso": lambda d: d.get("deadline_iso") is None or parse_date(d["deadline_iso"]) is not None,
}


def check_deck(data, where: str) -> dict:
    """``data`` as a deck of this version, or DeckError saying why it is not one."""
    if not isinstance(data, dict):
        raise DeckError(f"{where}: not a deck (a JSON object expected)")
    v = data.get("v")
    if _whole(v, 0) and v > DECK_V:
        raise DeckTooNew(f"{where}: deck v {v}, newer than this connector (v {DECK_V}): never overwritten")
    if v != DECK_V:
        raise DeckError(f"{where}: no deck version this connector reads (v {v!r})")
    problems = [key for key, ok in _DECK_KEYS.items() if not ok(data)]
    if problems:
        raise DeckError(f"{where}: not a valid deck ({', '.join(problems)})")
    return data


def load_deck(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise DeckError(f"{path}: not readable ({exc})") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise DeckError(f"{path}: not JSON ({exc})") from exc
    return check_deck(data, str(path))


def backup_path(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def save_deck(path: Path, data: dict) -> None:
    """Write ``data`` over the deck at ``path`` atomically, keeping the previous deck as ``<name>.bak``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)
        fh.flush()
        os.fsync(fh.fileno())
    if path.exists():
        bak_tmp = path.with_name(path.name + ".bak.tmp")
        shutil.copyfile(path, bak_tmp)
        os.replace(bak_tmp, backup_path(path))
    os.replace(tmp, path)


def new_deck(deck_id: str, source_path: str = "", *, courses_at: list[str] | None = None, title: str = "", sheet: str | None = None,
             deadline_iso: str | None = None, new_per_day: int = NEW_PER_DAY,
             session_cards: int = SESSION_CARDS) -> dict:
    """A deck on the workbook ``source_path``, or on the courses at ``courses_at``."""
    source = ({"kind": COURSE, "paths": [str(p) for p in courses_at]} if courses_at
              else {"kind": XLSX, "path": str(source_path), "sheet": sheet})
    data = {
        "v": DECK_V, "deck_id": deck_id, "title": title or deck_id.upper(),
        "source": source,
        "deadline_iso": deadline_iso, "new_per_day": new_per_day, "session_cards": session_cards,
        "cards": {}, "applied": {},
    }
    return check_deck(data, deck_id)


# --- the scheduler ---

def next_box(box: int, rating: int) -> int:
    """The box after a rating (``box`` 0: a new card)."""
    if rating <= 1:
        return 1
    if rating == 2:
        return max(1, box)
    return min(TOP_BOX, max(box, 0) + (1 if rating == 3 else 2))


def next_due(day: dt.date, box: int, deadline: dt.date | None) -> dt.date:
    due = day + dt.timedelta(days=BOX_DAYS[box])
    if deadline is not None and day < deadline and due >= deadline:
        due = max(day + dt.timedelta(days=1), deadline - dt.timedelta(days=1))
    return due


def review(state: dict | None, rating: int, day: dt.date, at_iso: str, card_hash: str,
           deadline: dt.date | None) -> dict:
    """A card's schedule after one rating on ``day``; ``state`` None (or of another question): a new card."""
    fresh = state is None or state.get("hash") != card_hash
    old = {} if fresh else state
    box = old.get("box") if _whole(old.get("box"), 1) and old.get("box") <= TOP_BOX else 0
    new_box = next_box(box, rating)
    out = dict(old)   # unknown keys kept
    out.update({
        "box": new_box,
        "due": next_due(day, new_box, deadline).isoformat(),
        "seen": old.get("seen") if isinstance(old.get("seen"), str) else day.isoformat(),
        "reviews": (old.get("reviews") if _whole(old.get("reviews"), 0) else 0) + 1,
        "lapses": (old.get("lapses") if _whole(old.get("lapses"), 0) else 0) + (1 if rating == 1 and box else 0),
        "last": at_iso,
        "hash": card_hash,
    })
    return out


def session(deck: dict, cards: list[xlsx.Card], day: dt.date) -> tuple[list[dict], int]:
    """Today's session (due cards most overdue first, then new ones) and how many cards are due in all today."""
    states = deck["cards"]
    due, new = [], []
    first_today = 0
    for order, card in enumerate(cards):
        st = states.get(card.card_id)
        if st is None or st.get("hash") != card.hash:
            new.append(card)
            continue
        if st.get("seen") == day.isoformat():
            first_today += 1
        when = parse_date(st.get("due"))
        if when is None or when <= day:
            box = st.get("box") if _whole(st.get("box"), 1) else 1
            due.append((when or day, box, order, card, st))
    due.sort(key=lambda x: (x[0], x[1], x[2]))
    room = max(0, deck.get("new_per_day", NEW_PER_DAY) - first_today)
    picked = [(c, st) for _, _, _, c, st in due] + [(c, None) for c in new[:room]]
    limit = deck.get("session_cards", SESSION_CARDS)
    shown = [{"card_id": c.card_id, "prompt": c.prompt, "answer": c.answer, "is_new": st is None,
              "ease_bucket": f"box {st['box']}" if st else "new"} for c, st in picked[:limit]]
    return shown, len(picked)


def priority(deadline: dt.date | None, day: dt.date) -> int:
    if deadline is None or deadline < day:
        return BASE_PRIORITY
    days = (deadline - day).days
    return min(100, BASE_PRIORITY + 2 * max(0, DEADLINE_RAMP_DAYS - days))


# --- one deck and its source ---

@dataclass
class _Source:
    key: tuple
    cards: list[xlsx.Card]
    skipped: dict[str, int]


class Deck:
    """One deck file and the cards of its source, re-read when either file changes."""

    def __init__(self, path: Path):
        self.path = path
        self.deck_id = path.stem
        self.data: dict | None = None
        self.error: DeckError | None = None
        self._deck_key = None
        self._source: _Source | None = None
        self.source_error: str | None = None

    @staticmethod
    def _key(path: Path):
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)

    def reload(self) -> bool:
        """Re-read what changed on disk; True when something did."""
        changed = False
        try:
            key = self._key(self.path)
        except OSError as exc:
            key = ("gone", str(exc))
        if key != self._deck_key:
            self._deck_key, changed = key, True
            try:
                data = load_deck(self.path)
                if data["deck_id"] != self.deck_id:
                    raise DeckError(f"{self.path}: holds deck {data['deck_id']!r}, not {self.deck_id!r} (its name)")
                self.data, self.error = data, None
            except FileNotFoundError:
                self.data, self.error = None, DeckError(f"{self.path}: gone")
            except DeckError as exc:
                self.data, self.error = None, exc
        if self.data is None:
            return changed
        src = self.data["source"]
        try:
            skey = source_key(src)
        except OSError as exc:
            err = f"{exc.filename or src.get('path')}: {exc.strerror or exc}"
            changed = changed or err != self.source_error
            self.source_error = err
            return changed   # the cards last read stay served
        if self._source is not None and self._source.key == skey:
            changed = changed or self.source_error is not None
            self.source_error = None
            return changed
        changed = True
        try:
            read = read_source(src)
        except SourceError as exc:
            self.source_error = str(exc)   # the cards last read, if any, stay served
            return changed
        self._source, self.source_error = _Source(skey, read.cards, read.skipped), None
        return changed

    @property
    def cards(self) -> list[xlsx.Card] | None:
        return self._source.cards if self._source else None

    @property
    def skipped(self) -> dict[str, int]:
        return self._source.skipped if self._source else {}

    def deadline(self) -> dt.date | None:
        return parse_date(self.data.get("deadline_iso")) if self.data else None

    def task(self, day: dt.date, now_ms: int, fallback_base: str) -> dict | None:
        if self.data is None or self.cards is None:
            return None
        shown, due_count = session(self.data, self.cards, day)
        if not shown:
            return None
        tid, deadline = task_id(self.deck_id), self.data.get("deadline_iso")
        title = str(self.data.get("title") or self.deck_id)
        return {
            "schema_version": contracts.SCHEMA_VERSION,
            "task_id": tid,
            "source": "academy",
            "external_ref": external_ref(self.deck_id),
            "title": f"{title}: {due_count} card(s) to review" if due_count != 1 else f"{title}: 1 card to review",
            "task_type": "memorization",
            "estimated_min": max(1, min(mapping.MAX_MIN, math.ceil(len(shown) * SECONDS_PER_CARD / 60))),
            "energy_cost": 3,
            "aversion_score": 3,
            "priority_signals": {"source_priority": priority(self.deadline(), day), "due_count": due_count,
                                 "deadline_iso": deadline},
            "backlink_uri": f"academy://{self.deck_id}",
            "fallback_url": f"{fallback_base.rstrip('/')}/api/tasks/{tid}",
            "updated_at_ms": int(now_ms),
            "project_context": {"project_slug": f"academy-{self.deck_id}", "deadline_iso": deadline},
            "academy_deck": {"deck_id": self.deck_id, "due_count": due_count, "study_mode": "active_recall",
                             "cards": shown},
        }

    def apply(self, event: dict, day: dt.date, at_iso: str) -> dict:
        """Schedule the event's card results in the deck, once per ``event_id``: ``{status, applied, unknown}``."""
        if self.data is None:
            raise DeckError(str(self.error or f"{self.path}: no deck"))
        if self.cards is None:
            raise SourceError(self.source_error or "the deck's source was never read")
        if event["event_id"] in self.data["applied"]:
            return {"status": "duplicate", "applied": 0, "unknown": 0}
        by_id = {c.card_id: c for c in self.cards}
        data = json.loads(json.dumps(self.data))   # a copy: the deck in memory changes only once written
        applied = unknown = 0
        for result in event["card_results"]:
            card = by_id.get(result["card_id"])
            if card is None:
                unknown += 1
                continue
            data["cards"][card.card_id] = review(data["cards"].get(card.card_id), result["rating"], day, at_iso,
                                                 card.hash, self.deadline())
            applied += 1
        data["applied"][event["event_id"]] = at_iso
        save_deck(self.path, data)
        self.data, self._deck_key = data, self._key(self.path)
        return {"status": "applied", "applied": applied, "unknown": unknown}

    def summary(self, day: dt.date) -> dict:
        out = {"deck_id": self.deck_id, "path": str(self.path)}
        if self.data is None:
            return {**out, "error": str(self.error)}
        boxes = {str(b): 0 for b in BOX_DAYS}
        hashes = {c.card_id: c.hash for c in self.cards or []}
        for cid, st in self.data["cards"].items():
            if hashes.get(cid) == st.get("hash") and str(st.get("box")) in boxes:
                boxes[str(st["box"])] += 1
        shown, due = session(self.data, self.cards, day) if self.cards is not None else ([], 0)
        return {**out, "title": self.data.get("title"), "source": self.data["source"],
                "source_error": self.source_error, "deadline_iso": self.data.get("deadline_iso"),
                "cards": len(self.cards) if self.cards is not None else None, "skipped": self.skipped,
                "boxes": boxes, "new": sum(1 for c in self.cards or [] if self.data["cards"].get(c.card_id, {})
                                           .get("hash") != c.hash),
                "due_today": due, "session": len(shown), "applied_events": len(self.data["applied"])}


# --- every deck of the state folder ---

class Library:
    """The decks of ``<state>/academy``: their tasks for fetchTasks, their outcomes from applyOutcome.

    Reading a workbook takes a second or more, and fetchTasks must answer within 3 s: the files are read by
    :meth:`refresh` (at the connector's start, then in its background), under a lock of their own, while
    ``tasks(refresh=False)`` builds the tasks from what is in memory without waiting for it. Applying an outcome
    takes the same lock (it reads the deck again first, and writes it)."""

    def __init__(self, folder: Path, now_ms: Callable[[], int], tz: dt.tzinfo | None = None):
        self.folder = Path(folder)
        self.now_ms, self.tz = now_ms, tz
        self.decks: dict[str, Deck] = {}     # replaced whole, never changed in place: readers take no lock
        self._io = threading.RLock()
        self._lock = threading.Lock()       # updated_at_ms and the day
        self._day: dt.date | None = None
        self.updated_at_ms = 0

    def day(self, ms: int) -> dt.date:
        """The owner's day of a time (the machine's local date, or ``tz``'s)."""
        return dt.datetime.fromtimestamp(ms / 1000, tz=self.tz).date()

    def _moved(self, changed: bool) -> None:
        """A change, or a new day, moves ``updated_at_ms``."""
        with self._lock:
            now = self.now_ms()
            today = self.day(now)
            if changed or today != self._day:
                self._day, self.updated_at_ms = today, max(now, self.updated_at_ms + 1)

    def refresh(self) -> None:
        """Re-read the decks and the sources that changed on disk."""
        with self._io:
            found = {p.stem: p for p in sorted(self.folder.glob("*.json"))} if self.folder.is_dir() else {}
            decks = {d: self.decks.get(d) or Deck(p) for d, p in found.items()}
            changed = set(decks) != set(self.decks)
            for deck in decks.values():
                changed = deck.reload() or changed
            self.decks = decks
        self._moved(changed)

    def tasks(self, fallback_base: str, refresh: bool = True) -> tuple[list[dict], list[dict]]:
        """The decks' tasks now, and a warning per deck that cannot serve one; ``refresh`` False: from memory."""
        if refresh:
            self.refresh()
        else:
            self._moved(False)
        now, out, warnings = self.now_ms(), [], []
        for deck in self.decks.values():
            if deck.error is not None:
                warnings.append(contracts.error(contracts.SCHEMA_MISMATCH, str(deck.error)))
                continue
            if deck.source_error is not None:
                warnings.append(contracts.error(contracts.SOURCE_UNREACHABLE,
                                                f"deck {deck.deck_id}: {deck.source_error}"))
            t = deck.task(self.day(now), now, fallback_base)
            if t is not None:
                out.append(t)
        return out, warnings

    def owner(self, tid: str) -> str | None:
        """The deck id whose task this is, or None (from memory)."""
        return next((d for d in self.decks if task_id(d) == tid), None)

    def apply(self, deck_id: str, event: dict) -> dict:
        with self._io:
            self.refresh()
            deck = self.decks.get(deck_id)
            if deck is None:
                raise DeckError(f"deck {deck_id}: gone")
            out = deck.apply(event, self.day(event["ended_at_ms"]), mapping.iso(event["ended_at_ms"]))
        if out["status"] == "applied":
            self._moved(True)
        return out

    def summaries(self) -> list[dict]:
        self.refresh()
        today = self.day(self.now_ms())
        return [d.summary(today) for d in self.decks.values()]
