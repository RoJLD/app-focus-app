"""The three messages of ADR-001 v1.1.0 against the schema: the connector's own validator, and jsonschema's when it
is installed (the two must agree)."""

import copy
import json

import pytest
from conftest import FIXTURES

from focus_connector import contracts, mapping

TASK = mapping.tasks(json.loads((FIXTURES / "queue" / "all.json").read_text(encoding="utf-8")), 1_000,
                     "http://127.0.0.1:8765")[0]
EVENT = {
    "schema_version": "1.1.0", "event_id": "019378a0-2000-7000-8000-000000000001",
    "session_id": "019378a0-2000-7000-8000-000000000002", "task_id": TASK["task_id"], "device_id": "pc-1",
    "started_at_ms": 1_767_258_000_000, "ended_at_ms": 1_767_259_500_000, "actual_min": 25, "outcome": "paused",
    "post_energy": 3, "card_results": [{"card_id": "c-1", "rating": 4, "response_ms": 1200}],
}
LEASE = {
    "schema_version": "1.1.0", "session_id": EVENT["session_id"], "task_id": TASK["task_id"],
    "holder_device_id": "pc-1", "state": "running", "ends_at_ms": 1_767_259_500_000,
    "remaining_sec_when_paused": None, "expires_at_ms": 1_767_258_045_000, "revision": 1,
}
GOOD = [(contracts.TASK, TASK), (contracts.EVENT, EVENT), (contracts.LEASE, LEASE)]


def broken(message, path, value=KeyError):
    m = copy.deepcopy(message)
    node = m
    for key in path[:-1]:
        node = node[key]
    if value is KeyError:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return m


BAD = [
    (contracts.TASK, broken(TASK, ["task_id"], "not-a-uuid")),
    (contracts.TASK, broken(TASK, ["schema_version"], "2.0.0")),
    (contracts.TASK, broken(TASK, ["priority_signals", "source_priority"], 101)),
    (contracts.TASK, broken(TASK, ["priority_signals", "deadline_iso"], "2026-13-01")),
    (contracts.TASK, broken(TASK, ["title"], "")),
    (contracts.TASK, broken(TASK, ["estimated_min"], 1.5)),
    (contracts.TASK, broken(TASK, ["backlink_uri"])),
    (contracts.EVENT, broken(EVENT, ["outcome"], "finished")),
    (contracts.EVENT, broken(EVENT, ["card_results", 0, "rating"], 5)),
    (contracts.EVENT, broken(EVENT, ["post_energy"], True)),
    (contracts.EVENT, broken(EVENT, ["event_id"])),
    (contracts.EVENT, "not an object"),
    (contracts.LEASE, broken(LEASE, ["revision"], 0)),
    (contracts.LEASE, broken(LEASE, ["state"], "lost")),
]


@pytest.mark.parametrize("kind,message", GOOD, ids=[k for k, _ in GOOD])
def test_the_three_messages_hold_the_contract(kind, message):
    assert contracts.validate(message, kind) == []


@pytest.mark.parametrize("kind,message", BAD, ids=[f"{k}-{i}" for i, (k, _) in enumerate(BAD)])
def test_a_broken_message_is_refused_with_its_reason(kind, message):
    errors = contracts.validate(message, kind)
    assert errors and all(e.startswith(kind) for e in errors)


def test_an_unknown_key_is_allowed_and_ignored():
    assert contracts.validate({**EVENT, "a_newer_key": {"x": 1}}, contracts.EVENT) == []


@pytest.mark.parametrize("kind,message,ok", [(k, m, True) for k, m in GOOD] + [(k, m, False) for k, m in BAD])
def test_jsonschema_agrees(kind, message, ok):
    jsonschema = pytest.importorskip("jsonschema")
    root = contracts.schema()
    ref = {"$schema": root["$schema"], "$defs": root["$defs"], "$ref": f"#/$defs/{kind}"}
    validator = jsonschema.Draft202012Validator(ref, format_checker=jsonschema.FormatChecker())
    assert validator.is_valid(message) is ok


def test_the_error_codes_are_the_adr_s():
    assert {c: contracts.NAMES[c] for c in range(1, 6)} == {
        1: "SCHEMA_MISMATCH", 2: "AUTH_EXPIRED", 3: "SOURCE_UNREACHABLE", 4: "DUPLICATE_EVENT_IGNORED",
        5: "BACKLINK_NOT_FOUND"}
    assert contracts.error(4, "m") == {"code": 4, "name": "DUPLICATE_EVENT_IGNORED", "message": "m"}
