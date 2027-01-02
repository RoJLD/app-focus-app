"""The theatre on the focus app (focus_connector.theatre): the apps <state>/theatre.json names, their agendas merged
into the next session, a moved session told once, a task per show with lines to learn, read on the stand-in broker, and
an app unchanged without them. The apps' names here are invented."""

import datetime as dt
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from test_bus import SECRET, Broker, until
from test_connector import FAKE, call, env, event_for  # noqa: F401  (env: a fixture)

from focus_connector import bus, connector, contracts, mapping, server, theatre

WEB = Path(__file__).resolve().parents[1] / "src" / "focus_connector" / "web" / "index.html"
PARIS_WINTER = dt.timezone(dt.timedelta(hours=1))
NOW = int(dt.datetime(2026, 12, 13, 17, 0, tzinfo=PARIS_WINTER).timestamp() * 1000)
HOUR = 3600 * 1000
AGENDA = "hub/demo-troupe/etat/agenda"
MINE = "hub/demo-notebook/etat/agenda"
MOVED = "hub/demo-troupe/seance_deplacee"
MOVED_MINE = "hub/demo-notebook/seance_deplacee"
TEXTS = "hub/demo-notebook/etat/textes"
FOLLOWED = "hub/demo-director/etat/agenda"
APPS = theatre.Apps("demo-troupe", "demo-notebook", "demo-director")


def message(topic, data, **envelope):
    """The message the kit publishes on ``topic`` (contract 2)."""
    _, source, type_ = topic.split("/", 2)
    return json.dumps({"event_id": "0193a6f2-7c1e-7b3a-9f10-2c4d5e6f7b00", "type": type_, "source": source,
                       "ts": "2026-12-09T10:00:00.000Z", "schema_version": "1.0.0", "ledger_bucket": "perso",
                       "data": data, **envelope}, ensure_ascii=False).encode("utf-8")


def state(topic, *items, **envelope):
    return message(topic, {"items": list(items), "updatedAt": "2026-12-09T10:00:00.000Z"}, **envelope)


def session(id_="seance:3f2a", date="2026-12-13", heure="19:30", **more):
    return {"id": id_, "date": date, "titre": "Répétition, La Pièce", "genre": "répétition",
            **({"heure": heure} if heure else {}), **more}


def move(topic, avant=("2026-12-13", "19:30"), apres=("2026-12-14", "18:00"), id_="seance:3f2a"):
    return message(topic, {"id": id_, "titre": "Répétition, La Pièce",
                           "avant": dict(zip(("date", "heure"), avant)), "apres": dict(zip(("date", "heure"), apres))})


def show(id_="texte:9c1b", scenes=2, **more):
    return {"id": id_, "titre": "La Pièce", "scenes": scenes, "total": 5, **more}


class Now:
    ms = NOW

    def __call__(self):
        return self.ms


@pytest.fixture
def now():
    return Now()


@pytest.fixture
def stage(now):
    return theatre.Theatre(now, PARIS_WINTER, APPS)


def name_the_apps(state_dir, **doc):
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    (Path(state_dir) / theatre.APPS_FILE).write_text(json.dumps({"v": 1, **doc}), encoding="utf-8")


# --- the setting ---

def test_the_setting_names_the_apps_and_nothing_is_read_without_it(tmp_path):
    assert theatre.load_apps(tmp_path) == theatre.Apps() and theatre.Apps().topics == ()
    name_the_apps(tmp_path, troupe="demo-troupe", notebook="demo-notebook", director="demo-director")
    apps = theatre.load_apps(tmp_path)
    assert apps == APPS and sorted(apps.topics) == sorted([AGENDA, MINE, FOLLOWED, MOVED, MOVED_MINE, TEXTS])
    name_the_apps(tmp_path, director="demo-director")
    assert theatre.load_apps(tmp_path).topics == (FOLLOWED,)           # the director's app says its agenda, nothing else
    name_the_apps(tmp_path, troupe="demo-troupe", notebook="demo-notebook")
    assert theatre.load_apps(tmp_path) == theatre.Apps("demo-troupe", "demo-notebook")   # a file written before the director
    name_the_apps(tmp_path, troupe="demo-troupe", later="ignored")
    assert theatre.load_apps(tmp_path).topics == (AGENDA, MOVED)       # one app alone: its topics only
    path = tmp_path / theatre.APPS_FILE
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())              # as PowerShell 5.1 writes it
    assert theatre.load_apps(tmp_path).troupe == "demo-troupe"


@pytest.mark.parametrize("raw", [
    "{", "[]", "{}", '{"v": true, "troupe": "a"}', '{"v": 2, "troupe": "a"}', '{"v": 1, "troupe": "a/b"}',
    '{"v": 1, "notebook": "#"}', '{"v": 1, "troupe": 3}', '{"v": 1, "troupe": "a", "notebook": "a"}',
    '{"v": 1, "director": "+"}', '{"v": 1, "troupe": "a", "director": "a"}', '{"v": 1, "notebook": "a", "director": "a"}',
])
def test_a_setting_that_cannot_be_used_names_no_app_says_why_and_is_kept(tmp_path, now, raw):
    (tmp_path / theatre.APPS_FILE).write_text(raw, encoding="utf-8")
    apps = theatre.load_apps(tmp_path)
    assert apps.topics == () and theatre.APPS_FILE in apps.error
    assert theatre.Theatre(now, PARIS_WINTER, apps).summary()["error"] == apps.error
    assert (tmp_path / theatre.APPS_FILE).read_text(encoding="utf-8") == raw


# --- the agenda ---

def test_the_two_agendas_are_one_and_the_notebook_s_hour_wins_whatever_comes_first(stage):
    other = session("seance:77", "2026-12-15", "20:00")
    assert stage.receive(MINE, state(MINE, session(heure="20:15")))
    assert stage.receive(AGENDA, state(AGENDA, session(fin="22:00"), other))
    got = stage.upcoming()
    assert [(i["id"], i["heure"]) for i in got] == [("seance:3f2a", "20:15"), ("seance:77", "20:00")]
    assert got[0]["starts_at_ms"] == NOW + 3 * HOUR + HOUR // 4


@pytest.mark.parametrize("order", [(FOLLOWED, AGENDA, MINE), (MINE, AGENDA, FOLLOWED)])
def test_a_session_the_director_follows_is_shown_once_and_the_other_apps_win(stage, order):
    agendas = {FOLLOWED: state(FOLLOWED, session("a", heure="18:00"), session("b", heure="18:30"), session("c", heure="21:00")),
               AGENDA: state(AGENDA, session("a", heure="19:00"), session("b", heure="19:30")),
               MINE: state(MINE, session("a", heure="20:00"))}
    for topic in order:
        assert stage.receive(topic, agendas[topic])
    assert [(i["id"], i["heure"]) for i in stage.upcoming()] == [("b", "19:30"), ("a", "20:00"), ("c", "21:00")]
    assert stage.receive(AGENDA, b"") and stage.receive(MINE, b"")      # the director's app alone is enough
    assert [(i["id"], i["heure"]) for i in stage.upcoming()] == [("a", "18:00"), ("b", "18:30"), ("c", "21:00")]
    assert not stage.receive("hub/demo-director/seance_deplacee", move("hub/demo-director/seance_deplacee"))


def test_what_has_started_is_left_out_and_a_day_without_an_hour_stays_all_day_after_the_others(stage, now):
    stage.receive(AGENDA, state(AGENDA, session("a", "2026-12-12"), session("b", heure="16:59"),
                                session("c", heure=None), session("d", heure="17:01")))
    assert [i["id"] for i in stage.upcoming()] == ["d", "c"]
    assert stage.upcoming()[1]["starts_at_ms"] is None
    now.ms += 7 * HOUR   # midnight
    assert stage.upcoming() == []


def test_an_empty_payload_or_an_empty_list_clears_one_app_s_agenda_only(stage):
    stage.receive(AGENDA, state(AGENDA, session("a")))
    stage.receive(MINE, state(MINE, session("b")))
    assert stage.receive(MINE, b"")
    assert [i["id"] for i in stage.upcoming()] == ["a"]
    assert stage.receive(AGENDA, state(AGENDA))
    assert stage.upcoming() == []


@pytest.mark.parametrize("payload", [
    b"\xff", state(MINE, session()),                                            # another app's message
    state(AGENDA, session(), schema_version="2.0.0"), message(AGENDA, {"items": None}), message(AGENDA, None),
    state(AGENDA, "x"), state(AGENDA, session(date="2026-02-30")), state(AGENDA, session(date="20261213")),
    state(AGENDA, session(heure="24:00")), state(AGENDA, session(fin="7:00")), state(AGENDA, session(id_="")),
    state(AGENDA, session(lien="javascript:alert(1)")),
])
def test_an_agenda_that_breaks_its_schema_is_set_aside_and_the_last_one_stays(stage, payload):
    assert stage.receive(AGENDA, state(AGENDA, session("kept")))
    assert not stage.receive(AGENDA, payload)
    assert [i["id"] for i in stage.upcoming()] == ["kept"]


# --- a session that moved ---

def test_a_move_told_by_both_apps_is_one_notice_with_one_key(stage, now):
    assert stage.receive(MOVED, move(MOVED))
    first = stage.moves()
    now.ms += 5000
    assert stage.receive(MOVED_MINE, move(MOVED_MINE))
    assert stage.moves() == first == [{
        "key": f"seance:3f2a|{NOW}", "id": "seance:3f2a", "titre": "Répétition, La Pièce",
        "avant": {"date": "2026-12-13", "heure": "19:30"}, "apres": {"date": "2026-12-14", "heure": "18:00"}}]


@pytest.mark.parametrize("order", [(MOVED, MOVED_MINE), (MOVED_MINE, MOVED)])
def test_when_the_two_hours_differ_the_notebook_s_is_the_one_shown(stage, order):
    apres = {MOVED: ("2026-12-14", "18:00"), MOVED_MINE: ("2026-12-14", "18:45")}
    for topic in order:
        assert stage.receive(topic, move(topic, apres=apres[topic]))
    assert [m["apres"]["heure"] for m in stage.moves()] == ["18:45"]


def test_a_session_moved_back_then_again_is_a_new_notice_and_the_troupe_speaks_again_later(stage, now):
    a, b = ("2026-12-13", "19:30"), ("2026-12-14", "18:00")
    keys = set()
    for avant, apres in ((a, b), (b, a), (a, b)):
        now.ms += 1000
        stage.receive(MOVED_MINE, move(MOVED_MINE, avant, apres))
        keys.add(stage.moves()[0]["key"])
    assert len(keys) == 3
    now.ms += HOUR
    stage.receive(MOVED, move(MOVED, b, ("2026-12-16", "18:00")))
    assert stage.moves()[0]["apres"]["date"] == "2026-12-16"


def test_a_move_to_a_time_already_passed_is_not_told_and_a_broken_one_is_set_aside(stage, now):
    assert stage.receive(MOVED, move(MOVED, apres=("2026-12-13", "17:30")))
    now.ms += HOUR
    assert stage.moves() == []
    assert not stage.receive(MOVED, move(MOVED, apres=("2026-12-14",)))        # no hour
    assert not stage.receive(MOVED, b"")
    for i in range(theatre.KEEP + 5):
        stage.receive(MOVED, move(MOVED, id_=f"seance:{i}"))
    assert len(stage.moves()) == theatre.KEEP


# --- the texts ---

def test_a_show_to_learn_is_a_valid_memorization_task_without_any_card(stage):
    assert stage.tasks("http://127.0.0.1:8765") == [] and stage.updated_at_ms() == 0
    assert stage.receive(TEXTS, state(TEXTS, show(pour="2026-12-18", lien="http://127.0.0.1:8870/")))
    task, = stage.tasks("http://127.0.0.1:8765")
    assert contracts.validate(task, contracts.TASK) == []
    assert task["external_ref"] == "demo-notebook:texte:9c1b" and task["task_id"] == mapping.task_id(task["external_ref"])
    assert task["title"] == "Apprendre mon texte, La Pièce" and task["task_type"] == "memorization"
    assert task["source"] == "todo" and task["estimated_min"] == theatre.SESSION_MIN and "academy_deck" not in task
    assert task["priority_signals"] == {"source_priority": 90, "due_count": 2, "deadline_iso": "2026-12-18"}
    assert task["backlink_uri"] == "http://127.0.0.1:8870/"


def test_without_a_date_or_a_link_or_once_the_date_has_passed_the_task_still_stands(stage, now):
    stage.receive(TEXTS, state(TEXTS, show(), show("texte:2", pour="2026-12-13")))
    plain, dated = stage.tasks("http://x")
    assert plain["priority_signals"]["deadline_iso"] is None and plain["backlink_uri"] == "demo-notebook://texte:9c1b"
    assert contracts.validate(plain, contracts.TASK) == []
    assert dated["priority_signals"]["deadline_iso"] == "2026-12-13"
    before = stage.updated_at_ms()
    now.ms += 24 * HOUR
    assert stage.updated_at_ms() > before                              # a new day: the page fetches the tasks again
    assert stage.tasks("http://x")[1]["priority_signals"]["deadline_iso"] is None


@pytest.mark.parametrize("change", [{"scenes": 0}, {"scenes": True}, {"total": "5"}, {"titre": ""}, {"pour": "bientôt"}])
def test_texts_that_break_their_schema_are_set_aside(stage, change):
    assert not stage.receive(TEXTS, state(TEXTS, {**show(), **change}))
    assert stage.tasks("http://x") == []


def test_a_topic_of_nobody_is_set_aside(stage):
    assert not stage.receive("hub/demo-troupe/etat/autre", state(AGENDA))


# --- the connector, the broker and the page's routes ---

def served(conn):
    httpd = server.serve(conn, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1]


def test_from_the_broker_to_the_page_s_routes_and_the_ledger(env, now):  # noqa: F811
    broker = Broker()
    name_the_apps(env["state"], troupe="demo-troupe", notebook="demo-notebook")
    conn = connector.Connector(FAKE, env["state"], now_ms=now, tz=PARIS_WINTER, bus=bus.Bus(broker.url, "focus", SECRET))
    httpd, port = served(conn)
    try:
        broker.publish_retained("demo-troupe", AGENDA, state(AGENDA, session()))   # before the connector reads
        broker.publish_retained("demo-notebook", TEXTS, state(TEXTS, show()))
        assert conn.listen_to_theatre(retry_s=0.05)
        until(lambda: conn.theatre.upcoming() and conn.theatre.updated_at_ms())
        _, body = call(port, "GET", "/api/theatre")
        assert body["next"]["id"] == "seance:3f2a" and body["now_ms"] == NOW and body["reading"] is True
        # the first snapshot of the Brain's queue is not there yet: the text is a task all the same
        status, body = call(port, "GET", "/api/tasks")
        assert status == 200 and [t["title"] for t in body["tasks"]] == ["Apprendre mon texte, La Pièce"]
        tid = body["tasks"][0]["task_id"]
        assert call(port, "GET", f"/api/tasks/{tid}")[1]["task"]["theatre_text"] == {"scenes": 2, "total": 5, "link": None}
        _, again = call(port, "GET", f"/api/tasks?since_ms={body['updated_at_ms']}")
        assert again["unchanged"] is True
        # learnt while the session ran: the outcome still names it
        now.ms += 1000
        broker.publish_retained("demo-notebook", TEXTS, state(TEXTS))
        until(lambda: conn.theatre.tasks("http://x") == [])
        _, after = call(port, "GET", f"/api/tasks?since_ms={body['updated_at_ms']}")
        assert after["ok"] and after["unchanged"] is False and after["tasks"] == []   # not the page's old list
        _, rec = call(port, "POST", "/api/outcomes", event_for(tid))
        assert rec["status"] == "recorded" and rec["external_ref"] == "demo-notebook:texte:9c1b" and "code" not in rec
        _, health = call(port, "GET", "/api/health")
        assert health["theatre"] == {"agendas": {"demo-troupe": 1}, "texts": 0, "moves": 0, "error": ""}
    finally:
        conn.stop()
        httpd.shutdown()
        httpd.server_close()
        broker.close()


def test_the_director_s_agenda_alone_reaches_the_page_s_route(env, now):  # noqa: F811
    broker = Broker()
    name_the_apps(env["state"], director="demo-director")
    conn = connector.Connector(FAKE, env["state"], now_ms=now, tz=PARIS_WINTER, bus=bus.Bus(broker.url, "focus", SECRET))
    httpd, port = served(conn)
    try:
        broker.publish_retained("demo-director", FOLLOWED, state(FOLLOWED, session()))
        assert conn.listen_to_theatre(retry_s=0.05)
        until(lambda: conn.theatre.upcoming())
        _, body = call(port, "GET", "/api/theatre")
        assert body["next"]["id"] == "seance:3f2a" and body["moves"] == [] and body["reading"] is True
        _, health = call(port, "GET", "/api/health")
        assert health["theatre"] == {"agendas": {"demo-director": 1}, "texts": None, "moves": 0, "error": ""}
    finally:
        conn.stop()
        httpd.shutdown()
        httpd.server_close()
        broker.close()


def test_with_the_bus_on_and_no_app_named_nothing_is_read(env, now):  # noqa: F811
    broker = Broker()
    conn = connector.Connector(FAKE, env["state"], now_ms=now, bus=bus.Bus(broker.url, "focus", SECRET))
    try:
        assert conn.listen_to_theatre() is False and conn.bus.readers == []
        assert conn.theatre_view()[1]["reading"] is False
    finally:
        conn.stop()
        broker.close()


def test_with_the_bus_off_there_is_no_session_no_notice_and_no_task(env, now):  # noqa: F811
    conn = connector.Connector(FAKE, env["state"], now_ms=now)
    assert conn.listen_to_theatre() is False
    assert conn.refresh()
    httpd, port = served(conn)
    try:
        status, body = call(port, "GET", "/api/theatre")
        assert status == 200 and body == {"ok": True, "now_ms": NOW, "next": None, "moves": [], "reading": False}
        _, tasks = call(port, "GET", "/api/tasks")
        assert tasks["tasks"] and not any("theatre_text" in t for t in tasks["tasks"])
    finally:
        conn.stop()
        httpd.shutdown()
        httpd.server_close()


def test_the_page_asks_for_the_theatre_and_keeps_the_notices_read():
    page = WEB.read_text(encoding="utf-8")
    assert 'callApi("/theatre")' in page and 'id="theatreNext"' in page and 'store.set("movesSeen"' in page


@pytest.mark.skipif(shutil.which("node") is None, reason="node reads the script")
def test_the_page_s_script_is_valid_javascript(tmp_path):
    script, = re.findall(r"<script>\n(.*?)</script>", WEB.read_text(encoding="utf-8"), re.S)
    (tmp_path / "page.js").write_text(script, encoding="utf-8")
    done = subprocess.run(["node", "--check", str(tmp_path / "page.js")], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
