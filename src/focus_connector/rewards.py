# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""A reward from Envies' pool after a completed session (the owner's brain, decision LG-3; Envies' SPEC §4).

Envies publishes its reward pool as the retained state ``hub/envies/etat/recompenses``: the open entries marked
« récompense possible », republished on each change, so the broker hands the last one to the connector each time it
subscribes (:meth:`.bus.Bus.listen`). Envies' kit writes the hub's contract 1 envelope (a later kit, contract 2, is
read the same way):

    {"type": "etat/recompenses", "source": "envies", "ts": "...", "version": 1,
     "data": {"entries": [{"entryId": "e1", "titre": "Une partie de Go", "liste": "Jeux", "kind": "jeux",
                           "duree": 30}], "updatedAt": "..."}}

``duree`` (minutes) is optional. :class:`Pool` keeps the last pool in memory; an empty retained payload clears it
(MQTT's rule). When a session completes, the PWA asks for its offer (``GET /api/rewards/offer?session_id=``): three
entries of the pool (fewer when the pool holds fewer), drawn once per session and kept, so that the end screen shows
the same three on every poll. The owner picks one (``POST /api/rewards/pick``); the connector publishes the event
``hub/focus/recompense_choisie`` (contract 1, version 1, :func:`pick_message`):

    {"type": "recompense_choisie", "source": "focus", "ts": "...", "version": 1,
     "data": {"entryId": "e1", "sessionId": "<the session's id>", "eventId": "<the pick's id>"}}

Envies records the pick once per ``eventId`` and marks the entry. One pick per session: the same pick again (its
``eventId``) answers the first one, another is refused. With the bus off, or an empty pool, nothing is offered. A pool
message that breaks the type's version 1 is set aside and counted in ``/api/health`` ``bus.reads``. Nothing is written
to disk: a restart forgets the offers and the picks (the broker hands the pool back at once; Envies keeps the picks).
"""

from __future__ import annotations

import random
import threading
from collections import OrderedDict

from .bus import APP, iso, read_envelope

TOPIC = "hub/envies/etat/recompenses"
POOL_TYPE, POOL_SOURCE, VERSION = "etat/recompenses", "envies", 1
PICK_TOPIC = "hub/focus/recompense_choisie"
PICK_TYPE = "recompense_choisie"
OFFERED = 3          # entries offered after a session
KEEP = 50            # sessions whose offer and pick are kept, the newest


def _text(v) -> bool:
    return isinstance(v, str) and v != ""


def _entry(e) -> dict | None:
    """One entry of the pool, ``{entryId, titre, liste, kind, duree?}``, or None when it breaks version 1."""
    if not isinstance(e, dict) or not all(_text(e.get(k)) for k in ("entryId", "titre", "liste", "kind")):
        return None
    duree = e.get("duree")
    if duree is not None and (not isinstance(duree, int) or isinstance(duree, bool) or duree < 0):
        return None
    return {"entryId": e["entryId"], "titre": e["titre"], "liste": e["liste"], "kind": e["kind"],
            **({"duree": duree} if duree is not None else {})}


def parse(payload: bytes) -> dict | None:
    """The pool of a ``hub/envies/etat/recompenses`` message (version 1), ``{entries, updatedAt}``, or None when it
    breaks it. Two entries with one id keep the first."""
    msg = read_envelope(payload, POOL_TYPE, POOL_SOURCE, VERSION)
    d = msg.get("data") if msg else None
    if not isinstance(d, dict) or not isinstance(d.get("entries"), list):
        return None
    entries = [_entry(e) for e in d["entries"]]
    if None in entries:
        return None
    unique: dict[str, dict] = {}
    for e in entries:
        unique.setdefault(e["entryId"], e)
    return {"entries": list(unique.values()), "updatedAt": d.get("updatedAt") if isinstance(d.get("updatedAt"), str) else None}


def pick_message(entry_id: str, session_id: str, event_id: str, ts_ms: int) -> dict:
    """The bus message of the owner's pick: the envelope of the focus app's other messages (contract 1), version 1."""
    return {"type": PICK_TYPE, "source": APP, "ts": iso(ts_ms), "version": VERSION,
            "data": {"entryId": entry_id, "sessionId": session_id, "eventId": event_id}}


class Pool:
    """Envies' last pool, the offer made after each session and the pick the owner made there, in memory."""

    def __init__(self):
        self._pool: dict | None = None
        self._offers: OrderedDict[str, list[str]] = OrderedDict()   # session id -> the entry ids offered
        self._picks: dict[str, dict] = {}                           # session id -> {entryId, eventId}
        self._lock = threading.Lock()

    def receive(self, topic: str, payload: bytes) -> bool:
        """A message read on the bus (:meth:`.bus.Bus.listen`'s handler): True when it was a pool (or its clearing),
        kept."""
        if topic != TOPIC:
            return False
        found = {"entries": [], "updatedAt": None} if payload == b"" else parse(payload)
        if found is None:
            return False
        with self._lock:
            self._pool = found
        return True

    def summary(self) -> dict:
        """What ``/api/health`` says of the pool: whether one came, its size and its ``updatedAt``."""
        with self._lock:
            pool = self._pool
        return {"received": pool is not None, "entries": len(pool["entries"]) if pool else 0,
                "updatedAt": pool["updatedAt"] if pool else None}

    def offer(self, session_id: str) -> list[dict]:
        """The entries offered after ``session_id``: drawn once from the pool (the session id seeds the draw), then
        the same ones while they stay in it; [] while the pool is empty or absent."""
        with self._lock:
            entries = {e["entryId"]: e for e in (self._pool or {}).get("entries", [])}
            ids = self._offers.get(session_id)
            if ids is None:
                if not entries:
                    return []
                # a draw seeded by the session (not a secret): the same three on every poll, even after a restart
                ids = random.Random(session_id).sample(sorted(entries), min(OFFERED, len(entries)))
                self._offers[session_id] = ids
                while len(self._offers) > KEEP:
                    gone, _ = self._offers.popitem(last=False)
                    self._picks.pop(gone, None)
            return [entries[i] for i in ids if i in entries]

    def offered(self, session_id: str, entry_id: str) -> dict | None:
        """The entry ``entry_id`` when it was offered after ``session_id`` and is still in the pool, else None."""
        return next((e for e in self.offer(session_id) if e["entryId"] == entry_id), None)

    def picked(self, session_id: str) -> dict | None:
        """The pick made after ``session_id``, ``{entryId, eventId}``, or None."""
        with self._lock:
            return self._picks.get(session_id)

    def record(self, session_id: str, entry_id: str, event_id: str) -> tuple[bool, dict]:
        """Keep the pick of ``session_id``: (True, it) when new, (False, the first one) when one was made already."""
        with self._lock:
            first = self._picks.get(session_id)
            if first is not None:
                return False, first
            self._picks[session_id] = {"entryId": entry_id, "eventId": event_id}
            return True, self._picks[session_id]
