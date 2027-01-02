# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The theatre in the focus app: the next session, a session that moved, the lines still to learn.

Three apps may say it on the hub's bus, each only once the person ticked it there: the *troupe*'s (the organiser's
agenda), the *notebook* (the actor's own) and the *director*'s (the rehearsals of the shows they follow). This code names
none of them: ``<state>/theatre.json`` does, on the PC that runs them (:func:`load_apps`), as their identities on the bus:

    {"v": 1, "troupe": "my-troupe-app", "notebook": "my-notebook-app", "director": "my-director-app"}

Any may be left out; without the file, nothing is read. Their topics and data, never a person's name, a place or a
word of a play:

- ``hub/<app>/etat/agenda`` (retained), the next two months: ``{items: [{id, date, heure?, fin?, titre, genre?,
  lien?}], updatedAt}``. A session has the same ``id`` in every app: the agendas are merged by it, the notebook's
  first, since its ``heure`` is the one the person is expected at, then the troupe's, where the session is written, then
  the director's, a copy of it. What has started or passed is left out.
- ``hub/<app>/seance_deplacee`` (an event, not retained: seen only while the connector runs): ``{id, titre, avant:
  {date, heure}, apres: {date, heure}}``. The troupe's app and the notebook may say the same move: one notice per session
  (:meth:`_move`). The director's app says none.
- ``hub/<notebook>/etat/textes`` (retained): ``{items: [{id, titre, scenes, total, pour?, lien?}], updatedAt}``,
  a count of scenes per show. Each show is one focus task (:meth:`Theatre.tasks`).

The dates and hours are local to this machine, as the apps write them. An empty retained payload clears a state (MQTT's
rule). A message that breaks its schema's major 1 is set aside and counted in ``/api/health`` ``bus.reads``. All of it
lives in memory: the broker hands the states back at each connection. With the bus off, or without these apps, there
is no next session, no notice and no task, and the rest of the app is unchanged.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import academy, contracts, mapping
from .bus import read_envelope

APPS_V = 1
APPS_FILE = "theatre.json"
VERSION = 1                     # the major of the messages read
SESSION_MIN = 25                # a session on a text: the notebook counts scenes and gives no duration
KEEP = 50                       # moves kept, the newest
SAME_MOVE_MS = 3600 * 1000      # the troupe's word on a move the notebook told less than this before: the same move

_HOUR = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LINK = re.compile(r"^https?://\S+$")
_APP = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")   # an identity on the bus: one level of a topic, no wildcard


@dataclass(frozen=True)
class Apps:
    """The apps' identities on the bus, "" for one that is not set; ``error``: why the file was set aside."""

    troupe: str = ""
    notebook: str = ""
    director: str = ""
    error: str = ""

    @property
    def agendas(self) -> dict[str, str]:
        """Topic -> app, the one that wins on a session first."""
        return {f"hub/{app}/etat/agenda": app for app in (self.notebook, self.troupe, self.director) if app}

    @property
    def moves(self) -> dict[str, str]:
        return {f"hub/{app}/seance_deplacee": app for app in (self.notebook, self.troupe) if app}

    @property
    def texts(self) -> str:
        return f"hub/{self.notebook}/etat/textes" if self.notebook else ""

    @property
    def topics(self) -> tuple[str, ...]:
        return (*self.agendas, *self.moves, *([self.texts] if self.texts else []))


def load_apps(state_dir: Path | str) -> Apps:
    """``<state>/theatre.json``. No file: no app. A file of a newer version, or one that cannot be read, names no app
    either and says why: the timer never waits for the theatre. The file is never written here."""
    path = Path(state_dir) / APPS_FILE
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))   # PowerShell 5.1 writes a BOM
    except FileNotFoundError:
        return Apps()
    except (OSError, ValueError) as e:
        return Apps(error=f"{APPS_FILE} cannot be read ({type(e).__name__})")
    if not isinstance(doc, dict) or type(doc.get("v")) is not int or doc["v"] < 1:
        return Apps(error=f"{APPS_FILE} has no version v")
    if doc["v"] > APPS_V:
        return Apps(error=f"{APPS_FILE} is of version {doc['v']}, newer than this connector's {APPS_V}")
    names = [doc.get(k, "") for k in ("troupe", "notebook", "director")]
    if not all(isinstance(n, str) and (n == "" or _APP.match(n)) for n in names):
        return Apps(error=f"{APPS_FILE}: troupe, notebook and director are identities on the bus (a-z, 0-9 and -)")
    named = [n for n in names if n]
    if len(set(named)) < len(named):
        return Apps(error=f"{APPS_FILE}: two of troupe, notebook and director are the same app")
    return Apps(*names)


def _text(v) -> bool:
    return isinstance(v, str) and v != ""


def _day(v) -> bool:
    return isinstance(v, str) and bool(_DAY.match(v)) and academy.parse_date(v) is not None


def _hour(v) -> bool:
    return isinstance(v, str) and bool(_HOUR.match(v))


def _link(v) -> bool:
    return isinstance(v, str) and bool(_LINK.match(v))


def _count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 1


# each item's fields and their checks: required, then optional
_SESSION = ({"id": _text, "date": _day, "titre": _text},
            {"heure": _hour, "fin": _hour, "genre": lambda v: isinstance(v, str), "lien": _link})
_SHOW = ({"id": _text, "titre": _text, "scenes": _count, "total": _count}, {"pour": _day, "lien": _link})
_WHEN = ({"date": _day, "heure": _hour}, {})


def _fields(item, checks) -> dict | None:
    """The known fields of ``item``, or None when one is missing or breaks its check."""
    required, optional = checks
    if not isinstance(item, dict) or not all(check(item.get(k)) for k, check in required.items()):
        return None
    if not all(check(item[k]) for k, check in optional.items() if k in item):
        return None
    return {k: item[k] for k in (*required, *optional) if k in item}


def _items(payload: bytes, type_: str, source: str, checks) -> list[dict] | None:
    """The items of a retained state, one per ``id`` (the first), or None when the message breaks it."""
    if payload == b"":
        return []
    msg = read_envelope(payload, type_, source, VERSION)
    data = msg.get("data") if msg else None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return None
    items = [_fields(i, checks) for i in data["items"]]
    if None in items:
        return None
    unique: dict[str, dict] = {}
    for i in items:
        unique.setdefault(i["id"], i)
    return list(unique.values())


def parse_agenda(payload: bytes, source: str) -> list[dict] | None:
    return _items(payload, "etat/agenda", source, _SESSION)


def parse_texts(payload: bytes, source: str) -> list[dict] | None:
    return _items(payload, "etat/textes", source, _SHOW)


def parse_move(payload: bytes, source: str) -> dict | None:
    """``{id, titre, avant, apres}`` of a ``seance_deplacee`` message, or None when it breaks it."""
    msg = read_envelope(payload, "seance_deplacee", source, VERSION)
    d = msg.get("data") if msg else None
    if not isinstance(d, dict) or not _text(d.get("id")) or not _text(d.get("titre")):
        return None
    before, after = _fields(d.get("avant"), _WHEN), _fields(d.get("apres"), _WHEN)
    if before is None or after is None:
        return None
    return {"id": d["id"], "titre": d["titre"], "avant": before, "apres": after}


class Theatre:
    """The last word of the theatre apps, in memory."""

    def __init__(self, now_ms: Callable[[], int], tz: dt.tzinfo | None = None, apps: Apps | None = None):
        self.now_ms, self.tz, self.apps = now_ms, tz, apps or Apps()
        self._agenda_of, self._move_of = self.apps.agendas, self.apps.moves
        self._agendas: dict[str, list[dict]] = {}
        self._texts: list[dict] | None = None
        self._moves: OrderedDict[str, dict] = OrderedDict()   # session id -> its last move
        self._lock = threading.Lock()
        self._texts_day: dt.date | None = None
        self._texts_at_ms = 0

    # --- the bus ---

    def receive(self, topic: str, payload: bytes) -> bool:
        """A message read on the bus (:meth:`.bus.Bus.listen`'s handler): True when it was understood."""
        if topic in self._agenda_of:
            items = parse_agenda(payload, self._agenda_of[topic])
            if items is None:
                return False
            with self._lock:
                self._agendas[self._agenda_of[topic]] = items
            return True
        if self.apps.texts and topic == self.apps.texts:
            texts = parse_texts(payload, self.apps.notebook)
            if texts is None:
                return False
            with self._lock:
                self._texts = texts
                self._touch()
            return True
        if topic in self._move_of:
            move = parse_move(payload, self._move_of[topic])
            if move is None:
                return False
            self._move(move, self._move_of[topic])
            return True
        return False

    def _move(self, move: dict, source: str) -> None:
        """Keep a session's last move. Told again with the same ``apres``, it stays the notice already given; the
        troupe's hour does not replace the one the notebook just gave, which is the person's own."""
        now = self.now_ms()
        with self._lock:
            kept = self._moves.get(move["id"])
            if kept is not None:
                if kept["apres"] == move["apres"]:
                    return
                if source == self.apps.troupe and kept["source"] == self.apps.notebook and now - kept["at_ms"] < SAME_MOVE_MS:
                    return
                del self._moves[move["id"]]
            self._moves[move["id"]] = {**move, "source": source, "at_ms": now}
            while len(self._moves) > KEEP:
                self._moves.popitem(last=False)

    # --- the agenda ---

    def _start_ms(self, date: str, hour: str) -> int:
        return int(dt.datetime.fromisoformat(f"{date}T{hour}").replace(tzinfo=self.tz).timestamp() * 1000)

    def _today(self) -> dt.date:
        return dt.datetime.fromtimestamp(self.now_ms() / 1000, tz=self.tz).date()

    def upcoming(self) -> list[dict]:
        """The sessions not started yet, soonest first, each with ``starts_at_ms`` (null without an hour: such a
        session stays the whole of its day, after the others)."""
        with self._lock:
            merged: dict[str, dict] = {}
            for app in self._agenda_of.values():   # the first app that says a session wins
                for i in self._agendas.get(app, []):
                    merged.setdefault(i["id"], i)
        now, today, out = self.now_ms(), self._today().isoformat(), []
        for i in merged.values():
            at = self._start_ms(i["date"], i["heure"]) if "heure" in i else None
            if at > now if at is not None else i["date"] >= today:
                out.append({**i, "starts_at_ms": at})
        return sorted(out, key=lambda i: (i["date"], i.get("heure", "~"), i["id"]))

    def moves(self) -> list[dict]:
        """The moves to a time still to come, oldest first: ``key`` names a notice, so that a device shows it once."""
        with self._lock:
            kept = list(self._moves.values())
        return [{"key": f"{m['id']}|{m['at_ms']}", **{k: m[k] for k in ("id", "titre", "avant", "apres")}}
                for m in kept if self._start_ms(m["apres"]["date"], m["apres"]["heure"]) > self.now_ms()]

    # --- the texts ---

    def _touch(self) -> None:
        self._texts_day = self._today()
        self._texts_at_ms = max(self.now_ms(), self._texts_at_ms + 1)

    def updated_at_ms(self) -> int:
        """When the tasks last changed: a message, or a new day (a date to learn for may have passed); 0 before any."""
        with self._lock:
            if self._texts is not None and self._today() != self._texts_day:
                self._touch()
            return self._texts_at_ms

    def tasks(self, fallback_base: str) -> list[dict]:
        """One ``CanonicalFocusTask`` per show with scenes to learn. The contract's ``source`` has no word for the
        theatre: ``todo``, and the connector's own extension ``theatre_text`` says what it is. No card: the words
        never leave the notebook."""
        at = self.updated_at_ms()
        with self._lock:
            texts = list(self._texts or [])
        return [self._task(t, at, fallback_base) for t in texts]

    def _task(self, text: dict, at_ms: int, fallback_base: str) -> dict:
        ref = f"{self.apps.notebook}:{text['id']}"   # the notebook's identity first: no clash with another source
        today = self._today()
        tid = mapping.task_id(ref)
        deadline = academy.parse_date(text.get("pour"))
        if deadline is not None and deadline < today:
            deadline = None   # that session is behind; the notebook has not said the next one yet
        due = deadline.isoformat() if deadline else None
        return {
            "schema_version": contracts.SCHEMA_VERSION,
            "task_id": tid,
            "source": "todo",
            "external_ref": ref,
            "title": f"Apprendre mon texte, {text['titre']}",
            "task_type": "memorization",
            "estimated_min": SESSION_MIN,
            "energy_cost": 3,
            "aversion_score": 3,
            "priority_signals": {"source_priority": academy.priority(deadline, today), "due_count": text["scenes"],
                                 "deadline_iso": due},
            "backlink_uri": text.get("lien") or f"{self.apps.notebook}://{text['id']}",
            "fallback_url": f"{fallback_base.rstrip('/')}/api/tasks/{tid}",
            "updated_at_ms": at_ms,
            "theatre_text": {"scenes": text["scenes"], "total": text["total"], "link": text.get("lien")},
        }

    def summary(self) -> dict:
        """What ``/api/health`` says: which apps gave an agenda, how much is kept (no title), and why the file
        naming the apps was set aside (``error``, "" when it was not)."""
        with self._lock:
            agendas = {app: len(items) for app, items in self._agendas.items()}
            texts, moves = self._texts, len(self._moves)
        return {"agendas": agendas, "texts": len(texts) if texts is not None else None, "moves": moves,
                "error": self.apps.error}
