"""The connector and its server, end to end on a stand-in engine (tests/fake_brain.py): fetchTasks from the
snapshot within 3 s, applyOutcome recorded once (a double replay), the ADR's codes 0x01-0x05, an engine too old, the
loopback guard, the snapshot kept on disk."""

import http.client
import json
import re
import shutil
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from conftest import FIXTURES

from focus_connector import cli, connector, contracts, engine, mapping, server

FAKE = [sys.executable, str(Path(__file__).with_name("fake_brain.py"))]


@pytest.fixture
def env(tmp_path, monkeypatch):
    queue = tmp_path / "queue.json"
    shutil.copy(FIXTURES / "queue" / "all.json", queue)
    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("FAKE_QUEUE", str(queue))
    monkeypatch.setenv("FAKE_LEDGER", str(ledger))
    for name in ("FAKE_SLEEP", "FAKE_OLD", "FAKE_QUEUE_EXIT"):
        monkeypatch.delenv(name, raising=False)
    return {"queue": queue, "ledger": ledger, "state": tmp_path / "state", "mp": monkeypatch}


@pytest.fixture
def running(env):
    """A connector with one snapshot taken and its server on a free port."""
    conn = connector.Connector(FAKE, env["state"], now_ms=lambda: 1_767_258_000_000)
    httpd = server.serve(conn, 0)
    port = httpd.server_address[1]
    conn.fallback_base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield {**env, "conn": conn, "port": port}
    httpd.shutdown()
    httpd.server_close()


def call(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
    c.request(method, path, body=data, headers={"Content-Type": "application/json", **(headers or {})})
    r = c.getresponse()
    raw = r.read()
    c.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw.decode("utf-8")


def event_for(task_id, n=1):
    return {
        "schema_version": "1.1.0", "event_id": f"019378a0-3000-7000-8000-00000000000{n}",
        "session_id": "019378a0-3000-7000-8000-0000000000aa", "task_id": task_id, "device_id": "pc-1",
        "started_at_ms": 1_767_258_000_000, "ended_at_ms": 1_767_259_500_000, "actual_min": 25,
        "outcome": "completed", "post_energy": 3, "card_results": [],
    }


def ledger_lines(env):
    p = env["ledger"]
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


# --- fetchTasks ---

def test_before_the_first_snapshot_fetch_says_source_unreachable(running):
    status, body = call(running["port"], "GET", "/api/tasks")
    assert status == 503 and body["code"] == contracts.SOURCE_UNREACHABLE and not body["ok"]


def test_fetch_serves_the_snapshot_then_unchanged_since_its_time(running):
    assert running["conn"].refresh()
    status, body = call(running["port"], "GET", "/api/tasks?since_ms=0")
    assert status == 200 and body["ok"] and not body["unchanged"] and body["warning"] is None
    assert body["updated_at_ms"] == 1_767_258_000_000
    assert len(body["tasks"]) == 4
    for t in body["tasks"]:
        assert contracts.validate(t, contracts.TASK) == []
    status, again = call(running["port"], "GET", f"/api/tasks?since_ms={body['updated_at_ms']}")
    assert again["unchanged"] and again["tasks"] == []
    status, one = call(running["port"], "GET", f"/api/tasks/{body['tasks'][0]['task_id']}")
    assert status == 200 and one["task"] == body["tasks"][0]
    status, none = call(running["port"], "GET", "/api/tasks/nope")
    assert status == 404 and none["code"] == contracts.BACKLINK_NOT_FOUND


def test_a_title_with_newline_quotes_percent_dollar_and_entities_round_trips(running):
    running["conn"].refresh()
    _, body = call(running["port"], "GET", "/api/tasks")
    titles = [t["title"] for t in body["tasks"]]
    assert "Allow \"git push\"\nto 50% of $REMOTES & <mirrors>" in titles


def test_fetch_answers_within_3_s_while_a_slow_export_runs(running):
    assert running["conn"].refresh()           # a first snapshot, then the engine turns slow
    running["mp"].setenv("FAKE_SLEEP", "6")
    slow = threading.Thread(target=running["conn"].refresh, daemon=True)
    slow.start()
    time.sleep(0.2)
    t0 = time.monotonic()
    status, body = call(running["port"], "GET", "/api/tasks")
    assert time.monotonic() - t0 < 3.0
    assert status == 200 and len(body["tasks"]) == 4
    assert slow.is_alive()                     # the export was still running


def test_a_failed_refresh_keeps_the_snapshot_and_says_why(running):
    assert running["conn"].refresh()
    running["mp"].setenv("FAKE_QUEUE_EXIT", "1")
    assert not running["conn"].refresh()
    status, body = call(running["port"], "GET", "/api/tasks")
    assert status == 200 and len(body["tasks"]) == 4
    assert body["warning"]["code"] == contracts.SOURCE_UNREACHABLE and "unreadable" in body["warning"]["message"]


def test_a_queue_of_another_v_is_a_schema_mismatch(running):
    running["queue"].write_text(json.dumps([{"v": 2, "project": "p", "entries": []}]), encoding="utf-8")
    assert not running["conn"].refresh()
    status, body = call(running["port"], "GET", "/api/tasks")
    assert status == 503 and body["code"] == contracts.SCHEMA_MISMATCH and "v 2" in body["message"]


def test_a_queue_without_v_names_the_engine_needed(env):
    env["queue"].write_text(json.dumps([{"project": "p", "entries": []}]), encoding="utf-8")
    with pytest.raises(engine.QueueTooOld, match=r"brain >= 0\.8\.0"):
        engine.queue(FAKE)
    env["queue"].write_text("{not json", encoding="utf-8")
    with pytest.raises(engine.SchemaMismatch, match="not JSON"):
        engine.queue(FAKE)
    env["queue"].write_text(json.dumps({"v": 1, "project": "p"}), encoding="utf-8")
    with pytest.raises(engine.SchemaMismatch, match="entries"):
        engine.queue(FAKE)


def test_an_engine_not_installed_is_source_unreachable(env, tmp_path):
    conn = connector.Connector([str(tmp_path / "no-such-brain")], env["state"])
    assert not conn.refresh()
    assert conn.warning["code"] == contracts.SOURCE_UNREACHABLE and "not found" in conn.warning["message"]


# --- applyOutcome ---

def test_a_double_replay_records_the_minutes_once(running):
    running["conn"].refresh()
    tid = mapping.task_id("brain:orchard:wi-orchard-prune")
    status, first = call(running["port"], "POST", "/api/outcomes", event_for(tid))
    assert status == 200 and first["ok"] and first["status"] == "recorded" and "code" not in first
    assert first["external_ref"] == "brain:orchard:wi-orchard-prune"
    status, second = call(running["port"], "POST", "/api/outcomes", event_for(tid))
    assert status == 200 and second["ok"] and second["status"] == "duplicate"
    assert second["code"] == contracts.DUPLICATE_EVENT_IGNORED and second["name"] == "DUPLICATE_EVENT_IGNORED"
    lines = ledger_lines(running)
    assert len(lines) == 1
    assert lines[0]["external_ref"] == "brain:orchard:wi-orchard-prune" and lines[0]["minutes"] == 25


def test_an_outcome_for_a_task_that_left_the_queue_still_reaches_its_item(running):
    running["conn"].refresh()
    tid = mapping.task_id("brain:orchard:wi-orchard-prune")
    running["queue"].write_text(json.dumps([{"v": 1, "project": "orchard", "entries": []}]), encoding="utf-8")
    assert running["conn"].refresh()
    _, body = call(running["port"], "POST", "/api/outcomes", event_for(tid))
    assert body["status"] == "recorded" and body["external_ref"] == "brain:orchard:wi-orchard-prune"


def test_an_outcome_for_an_unknown_task_is_recorded_with_0x05(running):
    _, body = call(running["port"], "POST", "/api/outcomes", event_for("019378a0-1000-7000-8000-000000000009"))
    assert body["ok"] and body["status"] == "recorded" and body["code"] == contracts.BACKLINK_NOT_FOUND
    assert "external_ref" not in ledger_lines(running)[0]


@pytest.mark.parametrize("payload", [b"{not json", json.dumps({"event_id": "x"}).encode()])
def test_an_invalid_outcome_is_a_schema_mismatch_and_nothing_is_recorded(running, payload):
    status, body = call(running["port"], "POST", "/api/outcomes", payload)
    assert status == 422 and body["code"] == contracts.SCHEMA_MISMATCH
    assert ledger_lines(running) == []


def test_an_engine_without_focus_record_says_so_and_records_nothing(running):
    running["mp"].setenv("FAKE_OLD", "1")
    status, body = call(running["port"], "POST", "/api/outcomes", event_for(mapping.task_id("brain:x:y")))
    assert status == 503 and body["code"] == contracts.SOURCE_UNREACHABLE
    assert "brain focus record" in body["message"] and "0.8.0" in body["message"] and "0.7.1" in body["message"]
    assert ledger_lines(running) == []


def test_an_outcome_recorded_asks_for_a_refresh(running):
    running["conn"]._wake.clear()
    call(running["port"], "POST", "/api/outcomes", event_for(mapping.task_id("brain:x:y")))
    assert running["conn"]._wake.is_set()


# --- the loopback guard and the static PWA ---

@pytest.mark.parametrize("headers", [{"Origin": "https://elsewhere.example"}, {"Host": "evil.example:8765"},
                                     {"Origin": "null"}])
def test_another_site_or_host_is_refused_with_0x02(running, headers):
    status, body = call(running["port"], "POST", "/api/outcomes", event_for(mapping.task_id("brain:x:y")), headers)
    assert status == 403 and body["code"] == contracts.AUTH_EXPIRED
    assert ledger_lines(running) == []


def test_a_refusal_drains_the_body_so_the_client_gets_its_answer(running):
    # Closing a socket with unread bytes resets the connection (Windows, and Linux too): the client then loses the
    # 403. A body large enough to stay unread makes that reset near certain without the drain.
    body = {"pad": "x" * 600_000}
    for _ in range(10):
        status, answer = call(running["port"], "POST", "/api/outcomes", body, {"Origin": "https://elsewhere.example"})
        assert status == 403 and answer["code"] == contracts.AUTH_EXPIRED
    status, _ = call(running["port"], "POST", "/api/nowhere", body)
    assert status == 404


def test_the_page_s_own_origin_is_allowed(running):
    port = running["port"]
    status, _ = call(port, "GET", "/api/health", headers={"Origin": f"http://localhost:{port}",
                                                         "Host": f"localhost:{port}"})
    assert status == 200


def test_the_pwa_is_served_and_reads_the_connector_not_a_seed(running):
    status, html = call(running["port"], "GET", "/")
    assert status == 200 and "fetchTasks" in html and "SEED_TASKS" not in html
    assert '"/outcomes"' in html and "RETRY_MAX_MS = 60000" in html
    for path in ("/sw.js", "/manifest.json"):
        assert call(running["port"], "GET", path)[0] == 200
    status, _ = call(running["port"], "GET", "/nope")
    assert status == 404
    status, _ = call(running["port"], "POST", "/api/nope", {})
    assert status == 404


def test_the_page_wears_its_look_and_every_file_of_it_is_served(running):
    port = running["port"]
    _, html = call(port, "GET", "/")
    _, css = call(port, "GET", "/look.css")
    _, listed = call(port, "GET", "/look.json")
    _, worker = call(port, "GET", "/sw.js")
    listed = listed if isinstance(listed, dict) else json.loads(listed)
    # the script first (the first paint has its colours), then the colours, then the page's own styles
    assert html.index('src="./ui/look.js" data-look="focus"') < html.index('href="./look.css"') < html.index("<style>")
    assert listed["kind"] == "hubui.look/v1" and listed["id"] == "focus"
    for palette in listed["palettes"]:
        assert f'[data-palette="{palette["id"]}"]' in css
    used, given = set(re.findall(r"var\((--ui-[a-z-]+)", html)), set(re.findall(r"(--ui-[a-z-]+):", css))
    assert used and used <= given
    for path in ("/ui/look.js", "/look.css", "/look.json", "/fonts/sora-700.woff2"):
        assert f'".{path}"' in worker                       # kept for a page opened offline
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}") as answer:
            assert answer.status == 200 and answer.read()


def test_a_port_already_served_is_refused(running):
    with pytest.raises(OSError):
        server.serve(running["conn"], running["port"])


def test_health_reports_the_snapshot(running):
    running["conn"].refresh()
    _, body = call(running["port"], "GET", "/api/health")
    bus, lease_, rewards_ = body.pop("bus"), body.pop("lease"), body.pop("rewards")
    assert body.pop("theatre") == {"agendas": {}, "texts": None, "moves": 0, "error": ""}      # tests/test_theatre.py: on the bus
    assert body == {"ok": True, "updated_at_ms": 1_767_258_000_000, "tasks": 4, "warning": None, "decks": []}
    assert rewards_ == {"received": False, "entries": 0, "updatedAt": None}   # tests/test_reward_offer.py: a pool
    assert lease_ == {"revision": 0, "state": None, "holder": None, "expired": False, "outcomes_counted": 0}
    assert bus["enabled"] is False and bus["why"] == "HUB_BUS_URL is not set"   # tests/test_bus.py: on


# --- the snapshot on disk ---

def test_the_snapshot_survives_a_restart(env):
    first = connector.Connector(FAKE, env["state"], now_ms=lambda: 42)
    assert first.refresh()
    again = connector.Connector(FAKE, env["state"])
    assert again.updated_at_ms == 42 and len(again.tasks) == 4
    assert again.refs[mapping.task_id("brain:orchard:wi-orchard-prune")] == "brain:orchard:wi-orchard-prune"
    status, body = again.fetch_tasks(0)
    assert status == 200 and len(body["tasks"]) == 4


def test_a_snapshot_of_a_newer_connector_is_refused_and_kept(env):
    env["state"].mkdir()
    newer = env["state"] / "snapshot.json"
    newer.write_text(json.dumps({"v": 2, "tasks": [], "refs": {}}), encoding="utf-8")
    with pytest.raises(connector.StateTooNew):
        connector.Connector(FAKE, env["state"])
    assert json.loads(newer.read_text(encoding="utf-8"))["v"] == 2


@pytest.mark.parametrize("text", ["{torn", "[]", json.dumps({"v": 0, "tasks": [], "refs": {}})])
def test_an_unreadable_or_older_snapshot_is_rebuilt(env, text):
    env["state"].mkdir()
    (env["state"] / "snapshot.json").write_text(text, encoding="utf-8")
    conn = connector.Connector(FAKE, env["state"])
    assert conn.updated_at_ms == 0
    assert conn.refresh() and conn.updated_at_ms > 0


def test_the_background_refresh_takes_a_snapshot(env):
    conn = connector.Connector(FAKE, env["state"], refresh_s=60)
    conn.start()
    try:
        deadline = time.monotonic() + 20
        while not conn.updated_at_ms and time.monotonic() < deadline:
            time.sleep(0.05)
        assert conn.updated_at_ms
    finally:
        conn.stop()


# --- the command line ---

def test_check_on_an_engine_too_old_exits_3(env, capsys):
    env["mp"].setenv("FAKE_OLD", "1")
    env["queue"].write_text(json.dumps([{"project": "p", "entries": []}]), encoding="utf-8")
    assert cli.main(["check", "--brain", " ".join(f'"{a}"' for a in FAKE)]) == cli.EXIT_TOO_OLD
    err = capsys.readouterr().err
    assert "brain focus record" in err and "0.8.0" in err


def test_check_on_a_current_engine_exits_0(env, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_brain", lambda given: FAKE)
    assert cli.main(["check"]) == 0
    out = capsys.readouterr().out
    assert "brain 0.8.0" in out and "3 project(s), 7 entries" in out and "focus record: available" in out


def test_tasks_prints_the_mapped_tasks(env, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_brain", lambda given: FAKE)
    assert cli.main(["tasks", "--json"]) == 0
    tasks = json.loads(capsys.readouterr().out)
    assert len(tasks) == 4 and all(contracts.validate(t, contracts.TASK) == [] for t in tasks)
    assert cli.main(["tasks"]) == 0
    assert "brain:orchard:ddr-2026-01-01-pick-a-rootstock" in capsys.readouterr().out
    env["mp"].setenv("FAKE_QUEUE_EXIT", "1")
    assert cli.main(["tasks"]) == cli.EXIT_FAIL


def test_tasks_json_is_utf8_whatever_the_console_code_page(env, tmp_path):
    import os
    import subprocess
    queue = json.loads(env["queue"].read_text(encoding="utf-8"))
    queue[0]["entries"][0]["title"] = "Choose ≈ 4 m → 5 m"
    env["queue"].write_text(json.dumps(queue, ensure_ascii=False), encoding="utf-8")
    src = str(Path(__file__).resolve().parents[1] / "src")
    run_env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONPATH": src,
               "FOCUS_CONNECTOR_BRAIN": " ".join(f'"{a}"' for a in FAKE) if os.name == "nt" else
               " ".join(map(__import__("shlex").quote, FAKE))}
    out = subprocess.run([sys.executable, "-m", "focus_connector", "tasks", "--json"], capture_output=True, env=run_env,
                         timeout=60, check=False)
    assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
    assert "Choose ≈ 4 m → 5 m" in [t["title"] for t in json.loads(out.stdout.decode("utf-8"))]


def test_the_state_folder_and_brain_command_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("FOCUS_CONNECTOR_HOME", str(tmp_path))
    assert cli._state_dir("") == tmp_path
    assert cli._state_dir("x") == Path("x")
    monkeypatch.setenv("FOCUS_CONNECTOR_BRAIN", "brain --quiet")
    assert cli._brain("") == ["brain", "--quiet"]
