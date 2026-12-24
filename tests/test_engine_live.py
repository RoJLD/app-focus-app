"""The connector against a real engine (brain >= 0.8.0), in a scratch brain home: the double replay through the
engine's own ledger. Runs when FOCUS_CONNECTOR_LIVE_BRAIN names the engine's command; skipped otherwise (CI has none)."""

import json
import os
import shlex

import pytest

from focus_connector import connector, contracts, engine, mapping

LIVE = os.environ.get("FOCUS_CONNECTOR_LIVE_BRAIN", "")
pytestmark = pytest.mark.skipif(not LIVE, reason="FOCUS_CONNECTOR_LIVE_BRAIN not set: no real engine to run")


@pytest.fixture
def brain(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_HOME", str(tmp_path / "home"))
    cmd = shlex.split(LIVE, posix=(os.name != "nt"))
    if not engine.has_focus_record(cmd):
        pytest.skip(f"{LIVE}: no brain focus record ({engine.version(cmd)})")
    return cmd


def test_a_double_replay_through_the_real_engine_appends_one_line(brain, tmp_path):
    conn = connector.Connector(brain, tmp_path / "state")
    tid = mapping.task_id("brain:orchard:wi-orchard-prune")
    conn.refs[tid] = "brain:orchard:wi-orchard-prune"
    event = {
        "schema_version": "1.1.0", "event_id": "019378a0-4000-7000-8000-000000000001",
        "session_id": "019378a0-4000-7000-8000-000000000002", "task_id": tid, "device_id": "pc-1",
        "started_at_ms": 1_767_258_000_000, "ended_at_ms": 1_767_259_500_000, "actual_min": 25,
        "outcome": "completed", "post_energy": 3,
        "card_results": [{"card_id": "c-1\n\"%$&< é→≈", "rating": 3, "response_ms": 900}],
    }
    status, first = conn.apply_outcome(event)
    assert status == 200 and first["status"] == "recorded"
    status, second = conn.apply_outcome(event)
    assert status == 200 and second["status"] == "duplicate" and second["code"] == contracts.DUPLICATE_EVENT_IGNORED
    months = list((tmp_path / "home" / "ledger" / "focus").glob("*.jsonl"))
    lines = [json.loads(x) for f in months for x in f.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    line = lines[0]
    assert line["v"] == 1 and line["event_id"] == event["event_id"] and line["minutes"] == 25
    assert line["external_ref"] == "brain:orchard:wi-orchard-prune" and line["device"] == "pc-1"
    assert line["card_results"][0]["card_id"] == "c-1\n\"%$&< é→≈"
