"""The Brain's queue mapped to CanonicalFocusTask (FA-2 ids, FA-3 source, FA-4 rank) and outcomes to ledger lines."""

import json
import uuid

from conftest import FIXTURES

from focus_connector import contracts, mapping

DOCS = json.loads((FIXTURES / "queue" / "all.json").read_text(encoding="utf-8"))
BASE = "http://127.0.0.1:8765"


def by_ref(tasks):
    return {t["external_ref"]: t for t in tasks}


def test_the_namespace_and_a_task_id_are_frozen():
    # FA-2, a one-way door: these values never change, or every task the app has seen changes id.
    assert mapping.NAMESPACE == uuid.UUID("b887b10e-6618-55f0-b4e6-b8eabe7ae4d2")
    assert mapping.task_id("brain:orchard:wi-orchard-prune") == str(
        uuid.uuid5(mapping.NAMESPACE, "brain:orchard:wi-orchard-prune"))


def test_entries_map_to_refs_by_item_ddr_spec_and_permission():
    tasks = by_ref(mapping.tasks(DOCS, 1_000, BASE))
    assert set(tasks) == {
        "brain:orchard:ddr-2026-01-01-pick-a-rootstock",
        "brain:orchard:wi-orchard-prune",          # two entries on one item: one task
        "brain:orchard:spec-orchard-layout",       # a spec's questions: the spec, never a position
        "brain:lighthouse:perm-0a1b2c",
    }                                              # the "(other folders)" document is not a project: left out


def test_entries_on_one_item_are_one_task_ranked_by_its_best_entry():
    t = by_ref(mapping.tasks(DOCS, 1_000, BASE))["brain:orchard:wi-orchard-prune"]
    assert t["title"] == "Install the pruning saw"
    assert t["estimated_min"] == 6
    assert [e["id"] for e in t["brain_entry"]["entries"]] == ["wi-orchard-prune:external_blocker", "wi-orchard-prune:open"]
    assert t["brain_entry"]["entries"][0]["how"] == "brain queue done wi-orchard-prune:external_blocker"
    assert t["backlink_uri"] == "brain://orchard/wi-orchard-prune"
    assert t["fallback_url"] == f"{BASE}/api/tasks/{t['task_id']}"
    assert t["task_id"] == mapping.task_id("brain:orchard:wi-orchard-prune")


def test_the_deadline_is_only_a_due_a_person_stated_never_a_forecast():
    tasks = by_ref(mapping.tasks(DOCS, 1_000, BASE))
    assert tasks["brain:orchard:ddr-2026-01-01-pick-a-rootstock"]["priority_signals"]["deadline_iso"] == "2026-01-10"
    # held[].p50 is a forecast: never a deadline
    assert tasks["brain:orchard:wi-orchard-prune"]["priority_signals"]["deadline_iso"] is None
    assert tasks["brain:orchard:wi-orchard-prune"]["project_context"] == {"project_slug": "orchard", "deadline_iso": None}


def test_the_rank_is_the_band_then_the_score_within_it():
    tasks = mapping.tasks(DOCS, 1_000, BASE)
    prio = {t["external_ref"]: t["priority_signals"]["source_priority"] for t in tasks}
    assert prio["brain:orchard:ddr-2026-01-01-pick-a-rootstock"] == 100           # alone in "now": its top
    assert prio["brain:lighthouse:perm-0a1b2c"] == 69                              # best of "week"
    assert prio["brain:orchard:wi-orchard-prune"] == 40                            # lowest of "week"
    assert prio["brain:orchard:spec-orchard-layout"] == 39                         # alone in "later"
    assert [t["priority_signals"]["source_priority"] for t in tasks] == sorted(prio.values(), reverse=True)


def test_a_band_of_equal_scores_gives_equal_ranks_and_odd_values_are_tolerated():
    docs = [{"v": 1, "project": "p", "entries": [
        {"id": "ddr-a", "kind": "decision", "title": "", "minutes": True, "due": None, "band": "week", "score": 7},
        {"id": "ddr-b", "kind": "decision", "title": "B", "minutes": 900, "due": "", "band": "odd", "score": "x"},
        "not an entry", {"no": "id"}]}]
    tasks = by_ref(mapping.tasks(docs, 5, BASE))
    a, b = tasks["brain:p:ddr-a"], tasks["brain:p:ddr-b"]
    assert a["title"] == "ddr-a" and a["estimated_min"] == 1 and a["priority_signals"]["source_priority"] == 69
    assert b["estimated_min"] == 480 and b["brain_entry"]["band"] == "later"
    for t in (a, b):
        assert contracts.validate(t, contracts.TASK) == []


def test_every_mapped_task_holds_the_contract():
    for t in mapping.tasks(DOCS, 1_000, BASE):
        assert contracts.validate(t, contracts.TASK) == [], t["external_ref"]


def test_an_outcome_becomes_a_ledger_line_with_the_engine_s_typed_keys():
    event = {"schema_version": "1.1.0", "event_id": "e1", "session_id": "s1", "task_id": "t1", "device_id": "pc",
             "started_at_ms": 1_767_258_000_000, "ended_at_ms": 1_767_259_500_000, "actual_min": 25,
             "outcome": "completed", "post_energy": 3, "card_results": []}
    line = mapping.ledger_line(event, "brain:orchard:wi-orchard-prune")
    assert list(line)[:4] == ["v", "event_id", "session_id", "task_id"]
    assert line["external_ref"] == "brain:orchard:wi-orchard-prune"
    assert line["started_at"] == "2026-01-01T09:00:00.000Z" and line["ended_at"] == "2026-01-01T09:25:00.000Z"
    assert (line["minutes"], line["outcome"], line["device"], line["source"]) == (25, "completed", "pc", "focus-connector")
    assert "external_ref" not in mapping.ledger_line(event, None)
