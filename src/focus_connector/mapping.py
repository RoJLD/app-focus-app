# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The Brain's queue mapped to the app's tasks, and the app's outcomes mapped to the Brain's focus ledger.

**Ids (FA-2, a one-way door).** A Brain task's ``external_ref`` is ``brain:<project id>:<item or DDR id>`` and its
``task_id`` the UUIDv5 of that ``external_ref`` in the frozen namespace :data:`NAMESPACE` (itself the UUIDv5, in
``NAMESPACE_URL``, of the dossier's task URL that the FA ADR names): stable while the gesture on it changes. A queue
entry raised on an item (``<item>:open``, ``<item>:external_blocker``...) takes its item; a DDR takes its id; a spec's question
(``<spec>:<label>``) takes its spec, never its position; a permission takes its own id. Entries that share a ref are
one task.

**Rank (FA-4).** ``source_priority`` is the Brain's rank mapped to 0-100: the band picks a range (now 70-100, week
40-69, later 10-39) and the engine's score places the task in it, linearly between the band's lowest and highest
score. ``deadline_iso`` is the entry's ``due`` only (a date a person stated), never a forecast.

**Outcome to ledger line (FA-5).** A ``SessionOutcomeEvent`` becomes a line of ``brain focus record``: the engine's
typed keys (``event_id``, ``session_id``, ``task_id``, ``external_ref``, ``started_at``, ``ended_at``, ``minutes``,
``outcome``, ``device``) and the app's own keys kept as given (``source``, ``schema_version``, ``post_energy``,
``card_results``).
"""

from __future__ import annotations

import datetime as dt
import uuid

from . import contracts

NAMESPACE = uuid.UUID("b887b10e-6618-55f0-b4e6-b8eabe7ae4d2")
OTHER_FOLDERS = "(other folders)"   # the queue's document of denials outside every project: not a project
BANDS = {"now": (70, 100), "week": (40, 69), "later": (10, 39)}
BAND_ORDER = {"now": 0, "week": 1, "later": 2}
# The Brain carries no energy nor aversion signal for the owner's gestures: the neutral middle of 1..5.
ENERGY_COST = 3
AVERSION_SCORE = 3
MAX_MIN = 480


def external_ref(project: str, entry: dict) -> str:
    """``brain:<project>:<item or DDR id>`` of a queue entry."""
    key = entry.get("item") or str(entry["id"]).split(":", 1)[0]
    return f"brain:{project}:{key}"


def task_id(ref: str) -> str:
    """The stable task_id of an ``external_ref``."""
    return str(uuid.uuid5(NAMESPACE, ref))


def _priority(band: str, score: float, lo_hi: tuple[float, float]) -> int:
    lo, hi = BANDS.get(band, BANDS["later"])
    smin, smax = lo_hi
    if smax <= smin:
        return hi
    return lo + round((hi - lo) * (score - smin) / (smax - smin))


def _score(entry: dict) -> float:
    s = entry.get("score")
    return float(s) if isinstance(s, (int, float)) and not isinstance(s, bool) else 0.0


def _groups(docs: list[dict]) -> dict[str, tuple[str, list[dict]]]:
    """The queue's entries by external_ref, each group best entry first (band, then score)."""
    groups: dict[str, tuple[str, list[dict]]] = {}
    for doc in docs:
        project = doc.get("project")
        if not isinstance(project, str) or not project or project == OTHER_FOLDERS:
            continue
        for entry in doc.get("entries", []):
            if isinstance(entry, dict) and entry.get("id"):
                owner = entry.get("project") or project
                groups.setdefault(external_ref(owner, entry), (owner, []))[1].append(entry)
    for _, entries in groups.values():
        entries.sort(key=lambda e: (BAND_ORDER.get(e.get("band"), 3), -_score(e)))
    return groups


def _ranges(groups) -> dict[str, tuple[float, float]]:
    """Each band's lowest and highest score among the groups' best entries."""
    ranges: dict[str, tuple[float, float]] = {}
    for _, entries in groups.values():
        band, score = entries[0].get("band"), _score(entries[0])
        lo, hi = ranges.get(band, (score, score))
        ranges[band] = (min(lo, score), max(hi, score))
    return ranges


def _minutes(entries: list[dict]) -> int:
    total = sum(e["minutes"] for e in entries if isinstance(e.get("minutes"), int) and not isinstance(e["minutes"], bool))
    return max(1, min(MAX_MIN, total or 1))


def _task(ref: str, project: str, entries: list[dict], priority: int, now_ms: int, fallback_base: str) -> dict:
    top = entries[0]
    dues = sorted(e["due"] for e in entries if isinstance(e.get("due"), str) and e["due"])
    due = dues[0] if dues else None
    tid, key = task_id(ref), ref.split(":", 2)[2]
    return {
        "schema_version": contracts.SCHEMA_VERSION,
        "task_id": tid,
        "source": "brain",
        "external_ref": ref,
        "title": str(top.get("title") or key),
        "task_type": "admin",
        "estimated_min": _minutes(entries),
        "energy_cost": ENERGY_COST,
        "aversion_score": AVERSION_SCORE,
        "priority_signals": {"source_priority": priority, "due_count": 0, "deadline_iso": due},
        "backlink_uri": f"brain://{project}/{key}",
        "fallback_url": f"{fallback_base.rstrip('/')}/api/tasks/{tid}",
        "updated_at_ms": int(now_ms),
        "project_context": {"project_slug": project, "deadline_iso": due},
        # The connector's own extension (an optional key the 1.1.0 schema allows and other readers ignore):
        # the queue entries behind the task, with what the owner does to clear each.
        "brain_entry": {
            "band": top.get("band") if top.get("band") in BANDS else "later",
            "entries": [{"id": e["id"], "kind": e.get("kind"), "title": e.get("title"),
                         "minutes": e.get("minutes"), "how": e.get("how", "")} for e in entries],
        },
    }


def tasks(docs: list[dict], now_ms: int, fallback_base: str) -> list[dict]:
    """The ``CanonicalFocusTask`` list of the queue documents ``docs``, best first. ``fallback_base``: the
    connector's own URL (``http://127.0.0.1:8765``), under which each task has a page."""
    groups = _groups(docs)
    ranges = _ranges(groups)
    out = []
    for ref, (project, entries) in groups.items():
        band = entries[0].get("band")
        priority = _priority(band if band in BANDS else "later", _score(entries[0]), ranges.get(band, (0.0, 0.0)))
        out.append(_task(ref, project, entries, priority, now_ms, fallback_base))
    out.sort(key=lambda t: (-t["priority_signals"]["source_priority"], t["external_ref"]))
    return out


def iso(ms: int) -> str:
    """A Unix time in ms as an ISO 8601 UTC date-time with milliseconds (``2026-01-01T09:00:00.000Z``)."""
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def ledger_line(event: dict, ref: str | None) -> dict:
    """The focus ledger line of a valid ``SessionOutcomeEvent`` (``ref``: its task's external_ref, when known)."""
    line = {
        "v": 1,
        "event_id": event["event_id"],
        "session_id": event["session_id"],
        "task_id": event["task_id"],
    }
    if ref:
        line["external_ref"] = ref
    line.update({
        "started_at": iso(event["started_at_ms"]),
        "ended_at": iso(event["ended_at_ms"]),
        "minutes": event["actual_min"],
        "outcome": event["outcome"],
        "device": event["device_id"],
        "source": "focus-connector",
        "schema_version": event["schema_version"],
        "post_energy": event["post_energy"],
        "card_results": event["card_results"],
    })
    return line
