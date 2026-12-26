"""A reward from Envies' pool after a completed session (focus_connector.rewards): Envies publishes its pool as the
retained state hub/envies/etat/recompenses (decision LG-3, Envies' SPEC §4), the connector reads it on the stand-in
broker, offers three of its entries after a session (/api/rewards/offer) and publishes the owner's pick once as
hub/focus/recompense_choisie {entryId, sessionId, eventId} (/api/rewards/pick); nothing offered without the bus or
with an empty pool."""

import json
import sys
import threading
from pathlib import Path

import pytest
from test_bus import SECRET, Broker, until
from test_connector import FAKE, call, env, event_for  # noqa: F401  (env: a fixture)

from focus_connector import bus, connector, mapping, rewards, server, theatre

WEB = Path(__file__).resolve().parents[1] / "src" / "focus_connector" / "web" / "index.html"
NOW = 1_767_258_000_000
SESSION = "019378a0-3000-7000-8000-0000000000aa"   # event_for's session


def entries(n):
    """Invented entries of the pool: a title, its list, its kind, a duration on the even ones."""
    return [{"entryId": f"e{i}", "titre": f"Envie {i}", "liste": "Jeux", "kind": "jeux",
             **({"duree": 10 * (i + 1)} if i % 2 == 0 else {})} for i in range(n)]


def pool_message(items, version=1, **envelope):
    """The message Envies' kit publishes (contract 1): the pool's state, version 1."""
    return {"type": "etat/recompenses", "source": "envies", "ts": "2026-01-01T09:00:00.000Z", "version": version,
            "data": {"entries": items, "updatedAt": "2026-01-01T09:00:00.000Z"}, **envelope}


def raw(msg) -> bytes:
    return json.dumps(msg, ensure_ascii=False).encode("utf-8")


@pytest.fixture
def broker():
    b = Broker()
    yield b
    b.close()


# --- the pool's message ---

def test_the_pool_of_envies_v1_message_is_read_as_published():
    got = rewards.parse(raw(pool_message(entries(2))))
    assert got == {"entries": [{"entryId": "e0", "titre": "Envie 0", "liste": "Jeux", "kind": "jeux", "duree": 10},
                               {"entryId": "e1", "titre": "Envie 1", "liste": "Jeux", "kind": "jeux"}],
                   "updatedAt": "2026-01-01T09:00:00.000Z"}


def test_a_contract_2_envelope_of_the_same_major_is_read_too():
    msg = pool_message(entries(1))
    del msg["version"]
    msg.update(event_id="0193a6f2-7c1e-7b3a-9f10-2c4d5e6f7a8b", schema_version="1.2.0", ledger_bucket="perso")
    assert rewards.parse(raw(msg))["entries"][0]["entryId"] == "e0"
    assert rewards.parse(raw({**msg, "schema_version": "2.0.0"})) is None


@pytest.mark.parametrize("change", [
    {"version": 2}, {"version": True}, {"source": "focus"}, {"type": "recompenses"}, {"data": None},
    {"data": {"updatedAt": "x"}},                                                          # no entries
    {"data": {"entries": [{"entryId": "e", "titre": "t", "liste": "l"}]}},                 # no kind
    {"data": {"entries": [{"entryId": "", "titre": "t", "liste": "l", "kind": "k"}]}},
    {"data": {"entries": [{"entryId": "e", "titre": "t", "liste": "l", "kind": "k", "duree": "30"}]}},
    {"data": {"entries": [{"entryId": "e", "titre": "t", "liste": "l", "kind": "k", "duree": -1}]}},
    {"data": {"entries": ["e"]}},
])
def test_a_message_that_breaks_the_pool_s_v1_is_set_aside(change):
    assert rewards.parse(raw({**pool_message(entries(1)), **change})) is None


def test_a_payload_that_is_not_json_is_set_aside_and_an_id_twice_keeps_the_first():
    assert rewards.parse(b"\xff not json") is None
    twice = entries(2) + [{**entries(1)[0], "titre": "again"}]
    assert [e["titre"] for e in rewards.parse(raw(pool_message(twice)))["entries"]] == ["Envie 0", "Envie 1"]


def test_the_pick_is_the_focus_app_s_envelope_with_entry_session_and_event_ids():
    assert rewards.pick_message("e1", "s-1", "ev-1", NOW) == {
        "type": "recompense_choisie", "source": "focus", "ts": "2026-01-01T09:00:00.000Z", "version": 1,
        "data": {"entryId": "e1", "sessionId": "s-1", "eventId": "ev-1"}}


# --- the offer ---

def test_three_entries_are_offered_the_same_three_for_a_session_and_none_from_an_empty_pool():
    pool = rewards.Pool()
    assert pool.offer("s-1") == []                                    # no pool yet: nothing, and nothing kept
    assert not pool.receive("hub/envies/etat/autre", raw(pool_message(entries(8))))
    assert pool.receive(rewards.TOPIC, raw(pool_message(entries(8))))
    first = pool.offer("s-1")
    assert len(first) == rewards.OFFERED and len({e["entryId"] for e in first}) == 3
    assert pool.offer("s-1") == first                                 # every poll of the end screen: the same three
    assert len(pool.offer("s-2")) == 3
    # an entry Envies takes out of the pool leaves the offer; the others stay
    gone = first[0]["entryId"]
    assert pool.receive(rewards.TOPIC, raw(pool_message([e for e in entries(8) if e["entryId"] != gone])))
    assert pool.offer("s-1") == first[1:]
    assert pool.summary() == {"received": True, "entries": 7, "updatedAt": "2026-01-01T09:00:00.000Z"}
    # fewer than three: all of them; an empty pool, or a cleared state (an empty retained payload): none
    assert pool.receive(rewards.TOPIC, raw(pool_message(entries(2))))
    assert len(pool.offer("s-3")) == 2
    assert pool.receive(rewards.TOPIC, raw(pool_message([])))
    assert pool.offer("s-4") == []
    assert pool.receive(rewards.TOPIC, raw(pool_message(entries(2))))
    assert pool.receive(rewards.TOPIC, b"")
    assert pool.offer("s-5") == [] and pool.summary()["entries"] == 0


def test_the_offers_kept_are_bounded():
    pool = rewards.Pool()
    pool.receive(rewards.TOPIC, raw(pool_message(entries(5))))
    pool.offer("old")
    pool.record("old", "e0", "ev")
    for i in range(rewards.KEEP):
        pool.offer(f"s-{i}")
    assert pool.picked("old") is None and "old" not in pool._offers


# --- the connector, the broker and the PWA's routes ---

@pytest.fixture
def linked(env, broker):  # noqa: F811
    env["state"].mkdir(parents=True, exist_ok=True)
    (env["state"] / theatre.APPS_FILE).write_text('{"v": 1, "troupe": "demo-troupe", "notebook": "demo-notebook"}')
    conn = connector.Connector(FAKE, env["state"], now_ms=lambda: NOW, bus=bus.Bus(broker.url, "focus", SECRET))
    httpd = server.serve(conn, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield {**env, "conn": conn, "port": httpd.server_address[1], "broker": broker}
    conn.stop()
    httpd.shutdown()
    httpd.server_close()


def picks(broker):
    return [m for m in broker.messages if m["topic"] == rewards.PICK_TOPIC]


def test_after_a_completed_session_three_entries_are_offered_and_the_pick_is_published_once(linked):
    conn, port, broker = linked["conn"], linked["port"], linked["broker"]
    broker.publish_retained("envies", rewards.TOPIC, raw(pool_message(entries(6))))   # before the connector reads
    assert conn.listen_to_envies(retry_s=0.05)
    until(lambda: conn.pool.summary()["received"])                    # the retained state, at the subscription
    _, rec = call(port, "POST", "/api/outcomes", event_for(mapping.task_id("brain:x:y")))
    assert rec["status"] == "recorded"
    status, body = call(port, "GET", f"/api/rewards/offer?session_id={SESSION}")
    assert status == 200 and body["reading"] is True and body["why"] == "" and body["picked"] is None
    offer = body["offer"]
    assert len(offer) == 3 and all(e["liste"] == "Jeux" for e in offer)
    chosen = offer[1]["entryId"]
    pick = {"session_id": SESSION, "entry_id": chosen, "event_id": "019378a0-4000-7000-8000-000000000001",
            "device_id": "pc-1"}
    status, body = call(port, "POST", "/api/rewards/pick", pick)
    assert status == 200 and body == {"ok": True, "status": "published", "picked": chosen}
    until(lambda: picks(broker))
    sent = picks(broker)[0]
    assert sent["qos"] == 1 and sent["retain"] == 0
    assert sent["msg"]["type"] == "recompense_choisie" and sent["msg"]["source"] == "focus"
    assert sent["msg"]["version"] == 1 and sent["msg"]["data"] == {
        "entryId": chosen, "sessionId": SESSION, "eventId": "019378a0-4000-7000-8000-000000000001"}
    # the same pick again (a retry): answered, not sent again; another pick for the session: refused
    status, body = call(port, "POST", "/api/rewards/pick", pick)
    assert status == 200 and body["status"] == "duplicate" and body["code"] == 4
    other = {**pick, "entry_id": offer[0]["entryId"], "event_id": "019378a0-4000-7000-8000-000000000002"}
    status, body = call(port, "POST", "/api/rewards/pick", other)
    assert status == 409 and body["picked"] == chosen
    conn.bus.flush()
    assert len(picks(broker)) == 1
    _, body = call(port, "GET", f"/api/rewards/offer?session_id={SESSION}")
    assert body["picked"] == chosen
    _, health = call(port, "GET", "/api/health")
    assert health["rewards"] == {"received": True, "entries": 6, "updatedAt": "2026-01-01T09:00:00.000Z"}
    assert {"topic": rewards.TOPIC, "connected": True, "received": 1, "ignored": 0,
            "last_error": None} in health["bus"]["reads"]


def test_a_pool_changed_while_reading_reaches_the_next_offer_and_an_empty_one_offers_nothing(linked):
    conn, port, broker = linked["conn"], linked["port"], linked["broker"]
    conn.listen_to_envies(retry_s=0.05)
    until(lambda: conn.bus.reading(rewards.TOPIC).status()["connected"])
    _, body = call(port, "GET", "/api/rewards/offer?session_id=s-0")
    assert body["offer"] == [] and body["reading"] is True                  # no pool yet
    broker.publish_retained("envies", rewards.TOPIC, raw(pool_message([])))
    until(lambda: conn.pool.summary()["received"])
    _, body = call(port, "GET", "/api/rewards/offer?session_id=s-1")
    assert body["offer"] == []                                              # an empty pool
    broker.publish_retained("envies", rewards.TOPIC, raw(pool_message(entries(2), version=2)))
    until(lambda: conn.bus.reading(rewards.TOPIC).status()["ignored"] == 1)  # set aside, counted
    broker.publish_retained("envies", rewards.TOPIC, raw(pool_message(entries(2))))
    until(lambda: conn.pool.summary()["entries"] == 2)
    _, body = call(port, "GET", "/api/rewards/offer?session_id=s-2")
    assert sorted(e["entryId"] for e in body["offer"]) == ["e0", "e1"]


@pytest.mark.parametrize("pick, status, code", [
    ({"session_id": "s-1", "entry_id": "e9", "event_id": "ev-1"}, 409, 5),   # not offered after this session
    ({"session_id": "s-1", "entry_id": "e0"}, 422, 1),                       # no event id
    ({"session_id": "", "entry_id": "e0", "event_id": "ev-1"}, 422, 1),
])
def test_a_pick_not_offered_or_incomplete_is_refused_and_nothing_is_sent(linked, pick, status, code):
    conn, port, broker = linked["conn"], linked["port"], linked["broker"]
    broker.publish_retained("envies", rewards.TOPIC, raw(pool_message(entries(2))))
    conn.listen_to_envies(retry_s=0.05)
    until(lambda: conn.pool.summary()["received"])
    got_status, body = call(port, "POST", "/api/rewards/pick", {**pick, "device_id": "pc-1"})
    assert got_status == status and body["code"] == code
    conn.bus.flush()
    assert picks(broker) == []


def test_with_the_bus_off_nothing_is_offered_nor_published_and_the_route_says_why(env):  # noqa: F811
    conn = connector.Connector(FAKE, env["state"], now_ms=lambda: NOW)
    assert conn.listen_to_envies() is False
    conn.pool.receive(rewards.TOPIC, raw(pool_message(entries(4))))   # even with a pool kept, the bus off offers none
    httpd = server.serve(conn, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        status, body = call(port, "GET", "/api/rewards/offer?session_id=s-1")
        assert status == 200 and body == {"ok": True, "session_id": "s-1", "offer": [], "picked": None,
                                          "reading": False, "why": "HUB_BUS_URL is not set"}
        status, body = call(port, "GET", "/api/rewards/offer")
        assert status == 422 and body["code"] == 1
        status, body = call(port, "POST", "/api/rewards/pick",
                            {"session_id": "s-1", "entry_id": "e0", "event_id": "ev-1", "device_id": "pc-1"})
        assert status == 503 and body["code"] == 3 and "HUB_BUS_URL" in body["message"]
    finally:
        conn.stop()
        httpd.shutdown()
        httpd.server_close()


def test_start_reads_envies_pool_beside_plantes_round_and_the_theatre(linked):
    conn = linked["conn"]
    conn.start()
    until(lambda: conn.bus.reading(rewards.TOPIC) is not None)
    assert conn.listen_to_envies() is True and conn.listen_to_theatre() is True
    assert sorted(r.topic for r in conn.bus.readers) == sorted([rewards.TOPIC, "hub/plantes/pause", *conn.theatre.apps.topics])
    assert len(conn.bus.readers) == 7


def test_the_pwa_offers_the_entries_on_its_end_screen_and_posts_the_pick():
    page = WEB.read_text(encoding="utf-8")
    assert 'id="breakReward"' in page and "/rewards/offer?session_id=" in page and '"/rewards/pick"' in page
    assert "event_id: b.pickEventId" in page and "Récompense : choisis-en une" in page


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
