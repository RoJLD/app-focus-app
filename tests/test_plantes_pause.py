"""Plantes' round on the break screen (focus_connector.plantes, bus.Reader): after a completed session the connector
announces hub/focus/session_fin, Plantes answers on hub/plantes/pause with its round for that session (Plantes' SPEC
§5.8.1, catalogue v1), the connector reads it on the stand-in broker and the PWA gets it from /api/plantes/pause;
nothing when no round came or the bus is off."""

import json
import sys
import threading
import time
from pathlib import Path

import pytest
from test_bus import SECRET, Broker, until
from test_connector import FAKE, call, env, event_for  # noqa: F401  (env: a fixture)

from focus_connector import bus, connector, mapping, plantes, server

WEB = Path(__file__).resolve().parents[1] / "src" / "focus_connector" / "web" / "index.html"
NOW = 1_767_258_000_000


def pause_message(session_id, n=2, version=1, **data):
    """The message Plantes publishes (its kit's envelope, plantes/pause v1): invented plants."""
    plants = [{"plantId": f"p{i}", "nom": f"Plante {i}", **({"zoneId": "z-rebord"} if i == 0 else {})}
              for i in range(n)]
    return {"type": "pause", "source": "plantes", "ts": "2026-01-01T09:25:01.000Z", "version": version,
            "data": {"date": "2026-01-01", "aVerifier": n, "plantes": plants, "sessionId": session_id,
                     "minutes": max(2, min(15, n)), **data}}


def raw(msg) -> bytes:
    return json.dumps(msg, ensure_ascii=False).encode("utf-8")


@pytest.fixture
def broker():
    b = Broker()
    yield b
    b.close()


# --- the message ---

def test_the_round_of_plantes_v1_message_is_read_as_published():
    got = plantes.parse(raw(pause_message("s-1", 3)))
    assert got == {"sessionId": "s-1", "date": "2026-01-01", "aVerifier": 3, "minutes": 3,
                   "plantes": [{"plantId": "p0", "nom": "Plante 0", "zoneId": "z-rebord"},
                               {"plantId": "p1", "nom": "Plante 1"}, {"plantId": "p2", "nom": "Plante 2"}],
                   "ts": "2026-01-01T09:25:01.000Z"}


@pytest.mark.parametrize("change", [
    {"version": 2}, {"source": "maison"}, {"type": "soif"}, {"data": None},
    {"data": {"date": "2026-01-01", "aVerifier": 1, "plantes": [], "minutes": 2}},                 # no sessionId
    {"data": {"date": "2026-01-01", "aVerifier": True, "plantes": [], "sessionId": "s", "minutes": 2}},
    {"data": {"date": "2026-01-01", "aVerifier": 1, "plantes": {}, "sessionId": "s", "minutes": 2}},
    {"data": {"date": "2026-01-01", "aVerifier": 1, "plantes": [{"nom": "x"}], "sessionId": "s", "minutes": 2}},
    {"data": {"date": "2026-01-01", "aVerifier": 1, "plantes": [], "sessionId": "s", "minutes": "2"}},
])
def test_a_message_that_breaks_the_catalogue_s_v1_is_set_aside(change):
    assert plantes.parse(raw({**pause_message("s"), **change})) is None


def test_a_payload_that_is_not_json_is_set_aside():
    assert plantes.parse(b"\xff not json") is None
    assert plantes.parse(b"[1, 2]") is None


def test_rounds_keep_the_newest_per_session_a_bounded_number_and_forget_old_ones():
    now = [NOW]
    rounds = plantes.Rounds(lambda: now[0])
    assert rounds.receive(plantes.TOPIC, raw(pause_message("s-1", 1)))
    assert rounds.receive(plantes.TOPIC, raw(pause_message("s-1", 4)))   # Plantes again: the newest wins
    assert rounds.get("s-1")["aVerifier"] == 4
    assert not rounds.receive("hub/plantes/soif", raw(pause_message("s-2")))
    assert rounds.get("s-2") is None
    for i in range(plantes.KEEP + 1):
        rounds.receive(plantes.TOPIC, raw(pause_message(f"k-{i}")))
    assert rounds.get("s-1") is None and rounds.get(f"k-{plantes.KEEP}") is not None
    now[0] += plantes.MAX_AGE_MS + 1
    assert rounds.get(f"k-{plantes.KEEP}") is None


# --- the reader, against the stand-in broker ---

def test_the_reader_subscribes_at_qos_1_acknowledges_and_hands_each_message_on(broker):
    got = []
    r = bus.Reader("127.0.0.1", broker.port, "focus", SECRET, plantes.TOPIC, lambda t, p: got.append((t, p)) or True)
    r.start()
    until(lambda: r.status()["connected"])
    assert broker.subscribed == [("focus", plantes.TOPIC)]
    broker.inject(plantes.TOPIC, b'{"a": 1}')
    until(lambda: got and broker.acked)
    assert got == [(plantes.TOPIC, b'{"a": 1}')] and r.status()["received"] == 1 and r.status()["ignored"] == 0
    r.stop()


def test_a_refused_subscription_says_why_then_the_reader_tries_again(broker):
    broker.refuse_reads = True
    r = bus.Reader("127.0.0.1", broker.port, "focus", SECRET, plantes.TOPIC, lambda t, p: True, retry_s=0.05)
    r.start()
    until(lambda: r.status()["last_error"])
    assert "refused the subscription" in r.status()["last_error"] and not r.status()["connected"]
    broker.refuse_reads = False
    until(lambda: r.status()["connected"], s=10)
    assert r.status()["last_error"] is None
    r.stop()


def test_after_a_lost_connection_the_reader_connects_again_and_reads_on(broker):
    got = []
    r = bus.Reader("127.0.0.1", broker.port, "focus", SECRET, plantes.TOPIC, lambda t, p: got.append(p) or True,
                   retry_s=0.05)
    r.start()
    until(lambda: broker.readers)
    broker.drop_readers()
    until(lambda: r.connections >= 2 and broker.readers, s=10)
    broker.inject(plantes.TOPIC, b"{}")
    until(lambda: got)
    r.stop()


def test_a_handler_that_fails_counts_the_message_ignored_and_the_reading_goes_on(broker):
    def boom(topic, payload):
        raise ValueError("boom")
    r = bus.Reader("127.0.0.1", broker.port, "focus", SECRET, plantes.TOPIC, boom)
    r.start()
    until(lambda: r.status()["connected"])
    broker.inject(plantes.TOPIC, b"{}")
    until(lambda: r.status()["ignored"] == 1)
    assert r.status()["connected"]
    r.stop()


def test_a_silent_broker_is_a_loss(broker, monkeypatch):
    monkeypatch.setattr(bus, "TICK_S", 0.05)
    r = bus.Reader("127.0.0.1", broker.port, "focus", SECRET, plantes.TOPIC, lambda t, p: True, keepalive=1,
                   retry_s=5)
    monkeypatch.setattr(bus, "PINGREQ", b"")   # the pings never reach the broker: it answers none, stays silent
    r.start()
    until(lambda: r.status()["connected"])
    until(lambda: r.status()["last_error"], s=5)
    assert "silent" in r.status()["last_error"] and not r.status()["connected"]
    r.stop()


# --- the connector and the PWA's route ---

@pytest.fixture
def linked(env, broker):  # noqa: F811
    conn = connector.Connector(FAKE, env["state"], now_ms=lambda: NOW, bus=bus.Bus(broker.url, "focus", SECRET),
                               plantes_url="http://127.0.0.1:8787/")
    httpd = server.serve(conn, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield {**env, "conn": conn, "port": httpd.server_address[1], "broker": broker}
    conn.stop()
    httpd.shutdown()
    httpd.server_close()


def plantes_answers(broker, stop):
    """Plantes, as its SPEC §5.8.1 says: after each session_fin `completed`, its round for that session, as the
    identity plantes; nothing for another outcome."""
    seen = set()
    while not stop.is_set():
        for m in list(broker.messages):
            d = (m["msg"] or {}).get("data") or {}
            if m["topic"] == "hub/focus/session_fin" and d.get("outcome") == "completed" and d["eventId"] not in seen:
                seen.add(d["eventId"])
                bus.send_once("127.0.0.1", broker.port, "plantes", SECRET, plantes.TOPIC,
                              raw(pause_message(d["sessionId"], 3)))
        time.sleep(0.02)


def test_after_a_completed_session_the_break_gets_plantes_round_for_that_session(linked):
    conn, port, broker = linked["conn"], linked["port"], linked["broker"]
    assert conn.listen_to_plantes(retry_s=0.05)
    until(lambda: conn.bus.reading(plantes.TOPIC).status()["connected"])
    stop = threading.Event()
    threading.Thread(target=plantes_answers, args=(broker, stop), daemon=True).start()
    try:
        event = event_for(mapping.task_id("brain:x:y"))
        _, rec = call(port, "POST", "/api/outcomes", event)
        assert rec["status"] == "recorded"
        until(lambda: call(port, "GET", f"/api/plantes/pause?session_id={event['session_id']}")[1]["round"])
    finally:
        stop.set()
    status, body = call(port, "GET", f"/api/plantes/pause?session_id={event['session_id']}")
    assert status == 200 and body["reading"] is True and body["why"] == ""
    assert body["round"]["aVerifier"] == 3 and body["round"]["minutes"] == 3
    assert [p["nom"] for p in body["round"]["plantes"]] == ["Plante 0", "Plante 1", "Plante 2"]
    assert body["plantes_url"] == "http://127.0.0.1:8787/"
    # the session's own: another session has none
    _, other = call(port, "GET", "/api/plantes/pause?session_id=another-session")
    assert other["round"] is None and other["reading"] is True
    _, health = call(port, "GET", "/api/health")
    assert health["bus"]["reads"] == [{"topic": plantes.TOPIC, "connected": True, "received": 1, "ignored": 0,
                                       "last_error": None}]


def test_without_plants_due_no_round_comes_and_the_break_shows_none(linked):
    conn, port, broker = linked["conn"], linked["port"], linked["broker"]
    conn.listen_to_plantes(retry_s=0.05)
    until(lambda: conn.bus.reading(plantes.TOPIC).status()["connected"])
    # Plantes proposes nothing for an empty round; a message breaking the catalogue is counted, never shown
    bus.send_once("127.0.0.1", broker.port, "plantes", SECRET, plantes.TOPIC, raw(pause_message("s-x", version=2)))
    until(lambda: conn.bus.reading(plantes.TOPIC).status()["received"] == 1)
    status, body = call(port, "GET", "/api/plantes/pause?session_id=s-x")
    assert status == 200 and body == {"ok": True, "session_id": "s-x", "round": None, "reading": True, "why": "",
                                      "plantes_url": "http://127.0.0.1:8787/"}
    assert conn.bus.reading(plantes.TOPIC).status()["ignored"] == 1


def test_with_the_bus_off_nothing_is_read_and_the_route_says_why(env):  # noqa: F811
    conn = connector.Connector(FAKE, env["state"], now_ms=lambda: NOW)
    assert conn.listen_to_plantes() is False
    httpd = server.serve(conn, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        status, body = call(httpd.server_address[1], "GET", "/api/plantes/pause?session_id=s-1")
        assert status == 200 and body == {"ok": True, "session_id": "s-1", "round": None, "reading": False,
                                          "why": "HUB_BUS_URL is not set", "plantes_url": None}
        status, body = call(httpd.server_address[1], "GET", "/api/plantes/pause")
        assert status == 422 and body["code"] == 1
    finally:
        conn.stop()
        httpd.shutdown()
        httpd.server_close()


def test_start_reads_plantes_round_once_the_bus_is_on(linked):
    conn = linked["conn"]
    conn.start()
    until(lambda: conn.bus.reading(plantes.TOPIC) is not None)
    assert conn.listen_to_plantes() is True and [r.topic for r in conn.bus.readers].count(plantes.TOPIC) == 1


def test_a_broker_away_leaves_the_route_answering_with_its_reason(env):  # noqa: F811
    port = Broker()
    port.close()                                       # nobody listens there any more
    conn = connector.Connector(FAKE, env["state"], now_ms=lambda: NOW,
                               bus=bus.Bus(port.url, "focus", SECRET))
    conn.listen_to_plantes(retry_s=0.05)
    until(lambda: conn.bus.reading(plantes.TOPIC).status()["last_error"])
    status, body = conn.pause("s-1")
    assert status == 200 and body["round"] is None and body["reading"] is True and "Error" in body["why"]
    conn.stop()


def test_the_pwa_asks_for_its_session_s_round_and_shows_it_on_the_break_screen():
    page = WEB.read_text(encoding="utf-8")
    assert "/plantes/pause?session_id=" in page and 'id="breakPanel"' in page
    assert "Tournée : ${r.aVerifier} plante" in page and "(~${r.minutes} min)" in page


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
