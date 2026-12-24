# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Plantes' round on the focus app's break screen.

After a session ends ``completed``, the focus app announces it on the hub's bus (``hub/focus/session_fin``, :mod:`.bus`).
Plantes reads it and, when its home round has plants due, proposes that round for the break on ``hub/plantes/pause``
(an event, not retained), once per session (Plantes' SPEC §5.8.1):

    {"type": "pause", "source": "plantes", "ts": "...", "version": 1,
     "data": {"date": "2026-12-08", "aVerifier": 3, "plantes": [{"plantId": "...", "nom": "Gérard", "zoneId": "..."}],
              "sessionId": "<the session's id>", "minutes": 3}}

``minutes`` is about one a plant, 2 to 15. The connector reads that topic (:meth:`.bus.Bus.listen`) and keeps the last
rounds by ``sessionId`` in memory (:class:`Rounds`); the PWA asks for its session's round on its break screen
(``GET /api/plantes/pause?session_id=``) and shows « Tournée : N plantes (~M min) ». A message that breaks the
catalogue's v1 (another type, source or version, a field missing or of the wrong kind) is set aside and counted in
``/api/health`` ``bus.reads``. Nothing is written to disk: a restart forgets the rounds, and Plantes keeps its own.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable

from .bus import read_envelope

TOPIC = "hub/plantes/pause"
TYPE, SOURCE, VERSION = "pause", "plantes", 1
KEEP = 50                          # rounds kept, the newest; a break lasts minutes
MAX_AGE_MS = 6 * 3600 * 1000       # a round older than this is not shown


def _text(v) -> bool:
    return isinstance(v, str) and v != ""


def _count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


# the data fields of plantes/pause v1, each with its check
_FIELDS = {"sessionId": _text, "date": _text, "aVerifier": _count, "minutes": _count,
           "plantes": lambda v: isinstance(v, list)}


def _plant(p) -> dict | None:
    """One plant of the round, ``{plantId, nom, zoneId?}``, or None when it breaks the catalogue."""
    if not isinstance(p, dict) or not _text(p.get("plantId")) or not isinstance(p.get("nom"), str):
        return None
    return {"plantId": p["plantId"], "nom": p["nom"], **({"zoneId": p["zoneId"]} if _text(p.get("zoneId")) else {})}


def parse(payload: bytes) -> dict | None:
    """The round of a ``hub/plantes/pause`` message (catalogue v1), or None when it breaks it."""
    msg = read_envelope(payload, TYPE, SOURCE, VERSION)
    d = msg.get("data") if msg else None
    if not isinstance(d, dict) or not all(check(d.get(k)) for k, check in _FIELDS.items()):
        return None
    plants = [_plant(p) for p in d["plantes"]]
    if None in plants:
        return None
    return {"sessionId": d["sessionId"], "date": d["date"], "aVerifier": d["aVerifier"], "minutes": d["minutes"],
            "plantes": plants, "ts": msg.get("ts") if isinstance(msg.get("ts"), str) else None}


class Rounds:
    """The last rounds Plantes proposed, by session id, in memory."""

    def __init__(self, now_ms: Callable[[], int]):
        self.now_ms = now_ms
        self._by_session: OrderedDict[str, tuple[int, dict]] = OrderedDict()
        self._lock = threading.Lock()

    def receive(self, topic: str, payload: bytes) -> bool:
        """A message read on the bus (:meth:`.bus.Bus.listen`'s handler): True when it was a round, kept."""
        if topic != TOPIC:
            return False
        found = parse(payload)
        if found is None:
            return False
        with self._lock:
            self._by_session.pop(found["sessionId"], None)
            self._by_session[found["sessionId"]] = (self.now_ms(), found)
            while len(self._by_session) > KEEP:
                self._by_session.popitem(last=False)
        return True

    def get(self, session_id: str) -> dict | None:
        """The round proposed after ``session_id``, or None (none yet, none due, or too old)."""
        with self._lock:
            kept = self._by_session.get(session_id)
        if kept is None or self.now_ms() - kept[0] > MAX_AGE_MS:
            return None
        return kept[1]
