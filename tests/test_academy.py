"""The Academy deck (slice 2): the workbook read only, the Leitner scheduler kept with the deck, the deck file written
atomically with a backup and never reset when unreadable, its tasks served by fetchTasks and its outcomes scheduled
once by applyOutcome, the deck commands. Invented data only (tests/xlsx_maker.py: an orchard quiz)."""

import datetime as dt
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import FIXTURES, old_formats
from xlsx_maker import make_workbook, quiz_rows, right

from focus_connector import academy, cli, connector, contracts, mapping, xlsx

FAKE = [sys.executable, str(Path(__file__).with_name("fake_brain.py"))]
DAY = dt.date(2026, 1, 1)
NOON_MS = 1_767_268_800_000          # 2026-01-01 12:00 UTC
DAY_MS = 86_400_000
UTC = dt.timezone.utc


def event(task_id, results, n=1, ended_ms=NOON_MS):
    return {
        "schema_version": "1.1.0", "event_id": f"019378a0-5000-7000-8000-00000000000{n}",
        "session_id": "019378a0-5000-7000-8000-0000000000aa", "task_id": task_id, "device_id": "pc-1",
        "started_at_ms": ended_ms - 600_000, "ended_at_ms": ended_ms, "actual_min": 10, "outcome": "completed",
        "post_energy": 3, "card_results": [{"card_id": c, "rating": r, "response_ms": 4000} for c, r in results],
    }


@pytest.fixture
def quiz(tmp_path):
    return make_workbook(tmp_path / "quiz.xlsx", {"Questions": quiz_rows(6)})


@pytest.fixture
def deck_env(tmp_path, quiz, monkeypatch):
    """A state folder with the deck ``orchard`` on the quiz, a clock, and the stand-in engine."""
    state = tmp_path / "state"
    path = state / "academy" / "orchard.json"
    academy.save_deck(path, academy.new_deck("orchard", str(quiz), title="Orchard", sheet="Questions",
                                             new_per_day=3, session_cards=4))
    ledger = tmp_path / "ledger.jsonl"
    queue = tmp_path / "queue.json"
    shutil.copy(FIXTURES / "queue" / "all.json", queue)
    monkeypatch.setenv("FAKE_QUEUE", str(queue))
    monkeypatch.setenv("FAKE_LEDGER", str(ledger))
    for name in ("FAKE_SLEEP", "FAKE_OLD", "FAKE_QUEUE_EXIT"):
        monkeypatch.delenv(name, raising=False)
    now = [NOON_MS]
    return {"state": state, "path": path, "quiz": quiz, "ledger": ledger, "now": now, "mp": monkeypatch,
            "lib": academy.Library(state / "academy", lambda: now[0], UTC)}


# --- the workbook, read only ---

def test_the_workbook_s_questions_become_cards_and_the_rest_is_passed_over(quiz):
    before = quiz.read_bytes()
    read = xlsx.read_mcq(quiz)
    assert read.sheet == "Questions" and len(read.cards) == 6 and read.skipped == {}
    first, second = read.cards[0], read.cards[1]
    assert first.card_id == "q1"
    assert first.prompt == "Which apple ripens in week 1?\n\nA. Variety 1-a\nB. Variety 1-b\nC. Variety 1-c"
    assert first.answer == "A. Variety 1-a" and second.answer == "B. Variety 2-b"
    assert first.hash == "4c3f1c8c05605e9e"       # the fixtures of the deck format hold it
    assert quiz.read_bytes() == before            # read only


@pytest.mark.parametrize("shared", [True, False])
def test_rows_that_would_need_a_guess_are_skipped_with_their_reason(tmp_path, shared):
    rows = quiz_rows(2) + [
        [3, "3 - Only one choice?", right("Yes")],
        [4, "4 - None marked?", "a", "b", "c"],
        [5, "5 - Two marked?", right("a"), right("b"), "c"],
        [1, "1 - The same id again", right("a"), "b"],
        ["7.0", "7 - An id written 7.0, two choices", "x", right("y")],
        ["", "a note with no id", "a", right("b")],
    ]
    read = xlsx.read_mcq(make_workbook(tmp_path / "q.xlsx", {"S": rows}, shared=shared))
    assert [c.card_id for c in read.cards] == ["q1", "q2", "q7"]
    assert read.cards[2].answer == "B. y" and read.cards[2].prompt.startswith("An id written 7.0")
    assert read.skipped == {xlsx.ONE_CHOICE: 1, xlsx.NO_ANSWER: 1, xlsx.TWO_ANSWERS: 1, xlsx.DUPLICATE_ID: 1}


def test_a_sheet_is_chosen_by_name_and_a_wrong_one_or_file_is_an_error(tmp_path):
    book = make_workbook(tmp_path / "q.xlsx", {"Notes": [["nothing"]], "Questions": quiz_rows(2)})
    assert xlsx.read_mcq(book).cards == []
    assert len(xlsx.read_mcq(book, "Questions").cards) == 2
    with pytest.raises(xlsx.WorkbookError, match="no sheet 'Nope'.*Notes, Questions"):
        xlsx.read_mcq(book, "Nope")
    with pytest.raises(xlsx.WorkbookError, match="not found"):
        xlsx.read_mcq(tmp_path / "missing.xlsx")
    (tmp_path / "text.xlsx").write_text("not a zip", encoding="utf-8")
    with pytest.raises(xlsx.WorkbookError, match="not readable"):
        xlsx.read_mcq(tmp_path / "text.xlsx")


# --- the scheduler ---

@pytest.mark.parametrize("box,rating,after", [
    (0, 1, 1), (0, 2, 1), (0, 3, 1), (0, 4, 2),
    (3, 1, 1), (3, 2, 3), (3, 3, 4), (3, 4, 5), (5, 3, 5), (5, 4, 5),
])
def test_leitner_boxes(box, rating, after):
    assert academy.next_box(box, rating) == after


def test_a_review_is_never_set_after_the_day_before_the_deadline():
    assert academy.next_due(DAY, 5, None) == DAY + dt.timedelta(days=16)
    deadline = DAY + dt.timedelta(days=5)
    assert academy.next_due(DAY, 5, deadline) == deadline - dt.timedelta(days=1)
    assert academy.next_due(DAY, 1, deadline) == DAY + dt.timedelta(days=1)
    eve = deadline - dt.timedelta(days=1)
    assert academy.next_due(eve, 3, deadline) == eve + dt.timedelta(days=1)       # the exam day itself, at worst
    assert academy.next_due(deadline, 3, deadline) == deadline + dt.timedelta(days=4)   # after it: as usual


def test_a_review_counts_lapses_and_a_changed_question_starts_again():
    st = academy.review(None, 3, DAY, "t1", "h1", None)
    assert st["box"] == 1 and st["due"] == "2026-01-02" and st["seen"] == "2026-01-01" and st["reviews"] == 1
    st = academy.review({**st, "note": "kept"}, 4, DAY + dt.timedelta(days=1), "t2", "h1", None)
    assert st["box"] == 3 and st["reviews"] == 2 and st["lapses"] == 0 and st["note"] == "kept"
    st = academy.review(st, 1, DAY + dt.timedelta(days=5), "t3", "h1", None)
    assert st["box"] == 1 and st["lapses"] == 1 and st["seen"] == "2026-01-01"
    changed = academy.review(st, 3, DAY + dt.timedelta(days=6), "t4", "h2", None)
    assert changed["reviews"] == 1 and changed["lapses"] == 0 and changed["seen"] == "2026-01-07"


def test_a_session_takes_the_most_overdue_first_then_new_cards_within_the_day_s_allowance(quiz):
    cards = xlsx.read_mcq(quiz).cards
    h = {c.card_id: c.hash for c in cards}
    deck = academy.new_deck("orchard", str(quiz), new_per_day=2, session_cards=10)
    deck["cards"] = {
        "q2": {"box": 2, "due": "2025-12-30", "seen": "2025-12-20", "hash": h["q2"]},
        "q4": {"box": 1, "due": "2025-12-28", "seen": "2025-12-20", "hash": h["q4"]},
        "q5": {"box": 3, "due": "2026-01-09", "seen": "2025-12-20", "hash": h["q5"]},     # not due
        "q6": {"box": 1, "due": "2026-01-02", "seen": "2026-01-01", "hash": h["q6"]},     # first seen today
        "q3": {"box": 4, "due": "2025-12-25", "seen": "2025-12-01", "hash": "another question"},  # changed: new
    }
    shown, due = academy.session(deck, cards, DAY)
    assert [c["card_id"] for c in shown] == ["q4", "q2", "q1"]   # one new left today: 2 a day, q6 took one
    assert due == 3 and [c["is_new"] for c in shown] == [False, False, True]
    assert shown[0]["ease_bucket"] == "box 1" and shown[2]["ease_bucket"] == "new"
    deck["session_cards"] = 2
    assert [c["card_id"] for c in academy.session(deck, cards, DAY)[0]] == ["q4", "q2"]


def test_the_deck_s_rank_rises_over_the_last_25_days_before_its_deadline():
    assert academy.priority(None, DAY) == 50
    assert academy.priority(DAY + dt.timedelta(days=40), DAY) == 50
    assert academy.priority(DAY + dt.timedelta(days=5), DAY) == 90
    assert academy.priority(DAY, DAY) == 100
    assert academy.priority(DAY - dt.timedelta(days=1), DAY) == 50


# --- the deck file ---

def test_a_write_keeps_the_previous_deck_as_bak(deck_env):
    path = deck_env["path"]
    first = path.read_text(encoding="utf-8")
    assert not academy.backup_path(path).exists()
    data = academy.load_deck(path)
    data["title"] = "Orchard 2"
    academy.save_deck(path, data)
    assert academy.backup_path(path).read_text(encoding="utf-8") == first
    assert academy.load_deck(path)["title"] == "Orchard 2"
    assert not list(path.parent.glob("*.tmp"))


@pytest.mark.parametrize("after", [0, 1])
def test_a_write_cut_before_its_rename_leaves_the_previous_deck_whole(deck_env, faults, after):
    """The run killed between the writes: the deck is the previous one, never half of the new."""
    path = deck_env["path"]
    first = path.read_bytes()
    data = academy.load_deck(path)
    data["cards"]["q1"] = {"box": 2}
    faults.fail(os, "replace", after=after)     # 0: the .bak's rename fails; 1: the deck's own rename fails
    with pytest.raises(OSError):
        academy.save_deck(path, data)
    assert path.read_bytes() == first
    assert academy.load_deck(path)["cards"] == {}


@pytest.mark.parametrize("text,kind", [
    ("{not json", academy.DeckError),
    ('{"v": 1, "deck_id": "orchard", "cards": []}', academy.DeckError),
    ('{"v": 2, "deck_id": "orchard"}', academy.DeckTooNew),
    ('["a list"]', academy.DeckError),
])
def test_an_unreadable_deck_is_never_rewritten_nor_reset(deck_env, text, kind):
    path = deck_env["path"]
    path.write_text(text, encoding="utf-8")
    with pytest.raises(kind):
        academy.load_deck(path)
    lib = deck_env["lib"]
    tasks, warnings = lib.tasks("http://127.0.0.1:8765")
    assert tasks == [] and warnings[0]["code"] == contracts.SCHEMA_MISMATCH
    deck_id = lib.owner(academy.task_id("orchard"))
    assert deck_id == "orchard"
    with pytest.raises(academy.DeckError):
        lib.apply(deck_id, event(academy.task_id("orchard"), [("q1", 3)]))
    assert path.read_text(encoding="utf-8") == text


def test_the_older_and_newer_deck_files_are_read_and_unknown_keys_kept(deck_env, tmp_path):
    files = old_formats("academy-deck")
    assert [f.name for f in files] == ["older.json"]
    for name in ("older.json", "newer.json"):
        path = tmp_path / "decks" / "orchard.json"
        path.parent.mkdir(exist_ok=True)
        data = json.loads((FIXTURES / "formats" / "academy-deck" / "v1" / name).read_text(encoding="utf-8"))
        data["source"]["path"] = str(deck_env["quiz"])
        path.write_text(json.dumps(data), encoding="utf-8")
        lib = academy.Library(path.parent, lambda: NOON_MS, UTC)
        tasks, warnings = lib.tasks("http://127.0.0.1:8765")
        assert warnings == [] and len(tasks) == 1
        assert tasks[0]["academy_deck"]["cards"][0]["card_id"] == "q1"       # due today, reviewed before
        lib.apply("orchard", event(academy.task_id("orchard"), [("q1", 3)], n=7))
        written = json.loads(path.read_text(encoding="utf-8"))
        if name == "newer.json":
            assert written["algorithm"]["note"] == "a later release's key, kept as written"
            assert written["source"]["checksum"] == "a later release's key"
            assert written["cards"]["q1"]["stability"] == 4.5 and written["cards"]["q1"]["box"] == 4
        else:
            assert written["cards"]["q1"]["box"] == 3 and written["cards"]["q2"]["box"] == 1


# --- the decks served and scheduled ---

def test_a_deck_serves_one_memorization_task_by_the_contract(deck_env):
    tasks, warnings = deck_env["lib"].tasks("http://127.0.0.1:8765")
    assert warnings == [] and len(tasks) == 1
    t = tasks[0]
    assert contracts.validate(t, contracts.TASK) == []
    assert t["source"] == "academy" and t["task_type"] == "memorization"
    assert t["external_ref"] == "academy:orchard" and t["task_id"] == mapping.task_id("academy:orchard")
    assert t["academy_deck"]["due_count"] == 3 and len(t["academy_deck"]["cards"]) == 3   # 3 new a day
    assert t["title"] == "Orchard: 3 card(s) to review" and t["estimated_min"] == 3
    assert t["priority_signals"] == {"source_priority": 50, "due_count": 3, "deadline_iso": None}


def test_an_outcome_schedules_its_cards_once(deck_env):
    lib, tid = deck_env["lib"], academy.task_id("orchard")
    ev = event(tid, [("q1", 3), ("q2", 1), ("q3", 4), ("q99", 3)])
    assert lib.apply("orchard", ev) == {"status": "applied", "applied": 3, "unknown": 1}
    deck = academy.load_deck(deck_env["path"])
    assert {k: (v["box"], v["due"]) for k, v in deck["cards"].items()} == {
        "q1": (1, "2026-01-02"), "q2": (1, "2026-01-02"), "q3": (2, "2026-01-03")}
    once = deck_env["path"].read_bytes()
    assert lib.apply("orchard", ev) == {"status": "duplicate", "applied": 0, "unknown": 0}
    assert deck_env["path"].read_bytes() == once
    # Today's allowance of new cards is spent: nothing more until tomorrow.
    assert lib.tasks("http://x")[0] == []
    at = lib.updated_at_ms
    deck_env["now"][0] += DAY_MS
    tasks, _ = lib.tasks("http://x")
    assert lib.updated_at_ms > at
    assert [c["card_id"] for c in tasks[0]["academy_deck"]["cards"]] == ["q1", "q2", "q4", "q5", "q6"][:4]


def test_a_source_gone_keeps_the_cards_last_read_and_says_so(deck_env):
    lib = deck_env["lib"]
    assert len(lib.tasks("http://x")[0]) == 1
    moved = deck_env["quiz"].with_name("moved.xlsx")
    deck_env["quiz"].rename(moved)
    tasks, warnings = lib.tasks("http://x")
    assert len(tasks) == 1 and warnings[0]["code"] == contracts.SOURCE_UNREACHABLE
    assert "quiz.xlsx" in warnings[0]["message"]
    moved.rename(deck_env["quiz"])
    assert lib.tasks("http://x")[1] == []


def test_a_question_edited_in_the_workbook_is_read_again(deck_env):
    lib = deck_env["lib"]
    lib.apply("orchard", event(academy.task_id("orchard"), [("q1", 4)]))
    rows = quiz_rows(6)
    rows[2][1] = "1 - Which apple ripens first?"
    make_workbook(deck_env["quiz"], {"Questions": rows})
    os.utime(deck_env["quiz"], ns=(1, 1))      # a different mtime, whatever the file system's resolution
    deck_env["now"][0] += DAY_MS
    cards = lib.tasks("http://x")[0][0]["academy_deck"]["cards"]
    q1 = next(c for c in cards if c["card_id"] == "q1")
    assert q1["is_new"] and q1["prompt"].startswith("Which apple ripens first?")


def test_a_deck_file_named_for_another_deck_is_refused(deck_env):
    other = deck_env["path"].with_name("pears.json")
    shutil.copy(deck_env["path"], other)
    tasks, warnings = deck_env["lib"].tasks("http://x")
    assert len(tasks) == 1 and "holds deck 'orchard', not 'pears'" in warnings[0]["message"]


# --- through the connector ---

def test_the_connector_serves_the_deck_beside_the_brain_and_schedules_then_records(deck_env):
    conn = connector.Connector(FAKE, deck_env["state"], now_ms=lambda: deck_env["now"][0], tz=UTC)
    status, body = conn.fetch_tasks(0)
    assert status == 200 and [t["source"] for t in body["tasks"]] == ["academy"]   # before the Brain's snapshot
    assert body["warning"]["code"] == contracts.SOURCE_UNREACHABLE
    assert conn.refresh()
    status, body = conn.fetch_tasks(0)
    assert sorted(t["source"] for t in body["tasks"]) == ["academy"] + ["brain"] * 4 and body["warnings"] == []
    assert conn.fetch_tasks(body["updated_at_ms"])[1]["unchanged"]
    tid = academy.task_id("orchard")
    assert conn.task(tid)[1]["task"]["external_ref"] == "academy:orchard"
    ev = event(tid, [("q1", 3), ("q2", 3)])
    status, answer = conn.apply_outcome(ev)
    assert status == 200 and answer["status"] == "recorded" and answer["external_ref"] == "academy:orchard"
    assert answer["academy"] == {"status": "applied", "applied": 2, "unknown": 0}
    lines = [json.loads(x) for x in deck_env["ledger"].read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1 and lines[0]["external_ref"] == "academy:orchard" and len(lines[0]["card_results"]) == 2
    status, again = conn.apply_outcome(ev)
    assert status == 200 and again["code"] == contracts.DUPLICATE_EVENT_IGNORED
    assert again["academy"]["status"] == "duplicate"
    assert len(deck_env["ledger"].read_text(encoding="utf-8").splitlines()) == 1
    assert not conn.fetch_tasks(body["updated_at_ms"])[1]["unchanged"]      # the deck moved
    health = conn.health()
    assert health["decks"][0]["boxes"]["1"] == 2 and health["decks"][0]["applied_events"] == 1


def test_fetch_answers_from_memory_while_a_workbook_is_read_again(deck_env, monkeypatch):
    """Reading a real workbook takes a second or more: fetchTasks never waits for it (3 s budget)."""
    conn = connector.Connector(FAKE, deck_env["state"], now_ms=lambda: deck_env["now"][0], tz=UTC)
    real, started, release = xlsx.read_mcq, threading.Event(), threading.Event()

    def slow(*args, **kwargs):     # a read that lasts until the test has fetched
        started.set()
        release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(xlsx, "read_mcq", slow)
    os.utime(deck_env["quiz"], ns=(1, 1))      # the workbook changed: the next refresh reads it again
    reading = threading.Thread(target=conn.academy.refresh, daemon=True)
    reading.start()
    assert started.wait(5)
    t0 = time.monotonic()
    status, body = conn.fetch_tasks(0)
    assert time.monotonic() - t0 < 1.0 and status == 200
    assert [t["source"] for t in body["tasks"]] == ["academy"]
    assert reading.is_alive()                  # the read was still running
    release.set()
    reading.join(10)
    assert not reading.is_alive()


def test_a_deck_added_while_serving_is_found_by_the_next_refresh(deck_env, tmp_path):
    conn = connector.Connector(FAKE, deck_env["state"], now_ms=lambda: deck_env["now"][0], tz=UTC)
    other = make_workbook(tmp_path / "pears.xlsx", {"Q": quiz_rows(2)})
    academy.save_deck(deck_env["path"].with_name("pears.json"), academy.new_deck("pears", str(other)))
    assert len(conn.fetch_tasks(0)[1]["tasks"]) == 1
    conn.academy.refresh()
    assert sorted(t["external_ref"] for t in conn.fetch_tasks(0)[1]["tasks"]) == ["academy:orchard", "academy:pears"]


def test_an_outcome_for_a_broken_deck_waits_in_the_outbox(deck_env):
    conn = connector.Connector(FAKE, deck_env["state"], now_ms=lambda: deck_env["now"][0], tz=UTC)
    deck_env["path"].write_text("{broken", encoding="utf-8")
    status, body = conn.apply_outcome(event(academy.task_id("orchard"), [("q1", 3)]))
    assert status == 503 and body["code"] == contracts.SOURCE_UNREACHABLE and "waits" in body["message"]
    assert not deck_env["ledger"].exists() and deck_env["path"].read_text(encoding="utf-8") == "{broken"


def test_a_deck_not_written_answers_503_and_a_replay_completes_both(deck_env, faults):
    conn = connector.Connector(FAKE, deck_env["state"], now_ms=lambda: deck_env["now"][0], tz=UTC)
    ev = event(academy.task_id("orchard"), [("q1", 3)])
    faults.fail(academy, "save_deck")
    status, body = conn.apply_outcome(ev)
    assert status == 503 and "not written" in body["message"] and not deck_env["ledger"].exists()
    deck_env["mp"].undo()
    deck_env["mp"].setenv("FAKE_LEDGER", str(deck_env["ledger"]))
    deck_env["mp"].setenv("FAKE_QUEUE", str(deck_env["path"].parents[2] / "queue.json"))
    deck_env["mp"].setenv("FAKE_OLD", "1")          # now the engine is the one that fails
    status, body = conn.apply_outcome(ev)
    assert status == 503 and academy.load_deck(deck_env["path"])["cards"]["q1"]["box"] == 1
    deck_env["mp"].delenv("FAKE_OLD")
    status, body = conn.apply_outcome(ev)
    assert status == 200 and body["status"] == "recorded" and body["academy"]["status"] == "duplicate"
    assert academy.load_deck(deck_env["path"])["cards"]["q1"]["reviews"] == 1


# --- the deck commands ---

def test_deck_add_check_set_and_due(tmp_path, quiz, capsys):
    state = str(tmp_path / "st")
    assert cli.main(["deck", "add", "orchard", "--xlsx", str(quiz), "--state", state, "--deadline", "2026-12-10",
                     "--new-per-day", "2"]) == 0
    assert "6 card(s) from sheet 'Questions'" in capsys.readouterr().out
    assert cli.main(["deck", "add", "orchard", "--xlsx", str(quiz), "--state", state]) == 1
    assert "never replaced" in capsys.readouterr().err
    assert cli.main(["deck", "check", "--state", state]) == 0
    out = capsys.readouterr().out
    assert "6 card(s)" in out and "6 new" in out and "deadline 2026-12-10" in out
    assert cli.main(["deck", "set", "orchard", "--deadline", "", "--session-cards", "1", "--state", state]) == 0
    assert "deadline none" in capsys.readouterr().out
    assert cli.main(["deck", "set", "orchard", "--deadline", "soon", "--state", state]) == 1
    assert cli.main(["deck", "due", "--json", "--state", state]) == 0
    tasks = json.loads(capsys.readouterr().out)
    assert len(tasks) == 1 and len(tasks[0]["academy_deck"]["cards"]) == 1
    assert tasks[0]["academy_deck"]["due_count"] == 2


def test_deck_check_on_a_broken_deck_exits_1_and_leaves_it(tmp_path, quiz, capsys):
    state = tmp_path / "st"
    assert cli.main(["deck", "add", "orchard", "--xlsx", str(quiz), "--state", str(state)]) == 0
    path = state / "academy" / "orchard.json"
    path.write_text("{broken", encoding="utf-8")
    assert cli.main(["deck", "check", "--state", str(state)]) == 1
    assert "unreadable, left as it is" in capsys.readouterr().out
    assert cli.main(["deck", "set", "orchard", "--title", "x", "--state", str(state)]) == 1
    assert path.read_text(encoding="utf-8") == "{broken"


def test_deck_add_refuses_a_bad_id_or_workbook(tmp_path, capsys):
    assert cli.main(["deck", "add", "Bad Id", "--xlsx", "x", "--state", str(tmp_path)]) == 1
    assert cli.main(["deck", "add", "ok", "--xlsx", str(tmp_path / "none.xlsx"), "--state", str(tmp_path)]) == 1
    assert "not found" in capsys.readouterr().err
    assert not (tmp_path / "academy" / "ok.json").exists()
