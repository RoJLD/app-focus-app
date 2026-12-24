"""ActiveSessionSync (src/focus_connector/lease.py): the lease's rules, its file, its routes and event stream, the count
of each instant, and RISK-03's test with two simulated devices (tests/devices.py): start on the PC, take over on the
phone, airplane mode, no double count."""

import http.client
import itertools
import json
import random
import shutil
import sys
import threading
import uuid
from pathlib import Path

import pytest
from conftest import FIXTURES, old_formats
from devices import MIN, Clock, Device

from focus_connector import connector, contracts, lease, server

FAKE = [sys.executable, str(Path(__file__).with_name("fake_brain.py"))]
T0 = 1_767_258_000_000
TASK = "0b1f6c1e-2a4d-5f6e-8a9b-0c1d2e3f4a5b"
S1, S2 = "019378a0-3000-7000-8000-0000000000a1", "019378a0-3000-7000-8000-0000000000a2"


@pytest.fixture
def clock():
    return Clock(T0)


@pytest.fixture
def store(tmp_path, clock):
    return lease.LeaseStore(tmp_path, clock)


def claim(store, device, session=S1, **kw):
    body = {"device_id": device, "session_id": session, "task_id": TASK, "state": "running",
            "ends_at_ms": store.now_ms() + 25 * MIN, **kw}
    return store.claim(body)


def event(device, start, end, minutes=None, session=S1, eid=None):
    return {"schema_version": "1.1.0", "event_id": eid or str(uuid.uuid4()), "session_id": session, "task_id": TASK,
            "device_id": device, "started_at_ms": start, "ended_at_ms": end,
            "actual_min": round((end - start) / MIN) if minutes is None else minutes, "outcome": "completed",
            "post_energy": 3, "card_results": []}


# --- the rules ---

def test_a_claim_starts_a_lease_of_the_contract_that_expires_in_45_s(store, clock):
    got = claim(store, "pc")
    assert contracts.validate(got, contracts.LEASE) == []
    assert got["revision"] == 1 and got["holder_device_id"] == "pc" and got["state"] == "running"
    assert got["expires_at_ms"] == T0 + lease.EXPIRY_MS


def test_a_live_lease_is_taken_over_only_from_a_view_of_its_revision(store, clock):
    first = claim(store, "pc")
    with pytest.raises(lease.Conflict) as blind:
        claim(store, "phone")
    assert blind.value.why == "held"
    with pytest.raises(lease.Conflict):
        claim(store, "phone", revision=first["revision"] - 1)
    clock.advance(10 * MIN)
    took = store.claim({"device_id": "phone", "session_id": S1, "task_id": TASK, "revision": first["revision"],
                        "state": "paused", "remaining_sec_when_paused": 1})
    # the takeover keeps the session's timing as the phone saw it, not what its body says
    assert took["holder_device_id"] == "phone" and took["revision"] == 2
    assert took["state"] == "running" and took["ends_at_ms"] == first["ends_at_ms"]


def test_an_expired_lease_is_free_and_its_holder_may_renew_it_if_nobody_took_it(store, clock):
    first = claim(store, "pc")
    clock.advance(lease.EXPIRY_MS + 1)
    again = store.heartbeat({"device_id": "pc", "session_id": S1, "revision": first["revision"]})
    assert again["revision"] == 1 and again["expires_at_ms"] == clock() + lease.EXPIRY_MS
    clock.advance(lease.EXPIRY_MS + 1)
    took = claim(store, "phone", session=S2)   # no revision needed once expired
    assert took["holder_device_id"] == "phone" and took["revision"] == 2


def test_a_heartbeat_moves_the_expiry_only_and_tells_the_old_holder_it_lost(store, clock):
    first = claim(store, "pc")
    clock.advance(lease.HEARTBEAT_MS)
    beat = store.heartbeat({"device_id": "pc", "session_id": S1, "revision": 1})
    assert beat["revision"] == 1 and beat["expires_at_ms"] == clock() + lease.EXPIRY_MS
    store.claim({"device_id": "phone", "session_id": S1, "task_id": TASK, "revision": first["revision"]})
    with pytest.raises(lease.Conflict) as lost:
        store.heartbeat({"device_id": "pc", "session_id": S1, "revision": 1})
    assert lost.value.why == "lost"
    with pytest.raises(lease.Conflict) as stale:
        store.heartbeat({"device_id": "phone", "session_id": S1, "revision": 1})
    assert stale.value.why == "stale"


def test_an_update_is_a_compare_and_set_and_completed_is_final(store, clock):
    claim(store, "pc")
    paused = store.update({"device_id": "pc", "session_id": S1, "revision": 1, "state": "paused",
                           "remaining_sec_when_paused": 600})
    assert paused["revision"] == 2 and paused["ends_at_ms"] is None and paused["remaining_sec_when_paused"] == 600
    with pytest.raises(lease.Conflict):
        store.update({"device_id": "pc", "session_id": S1, "revision": 1, "state": "running", "ends_at_ms": 1})
    done = store.update({"device_id": "pc", "session_id": S1, "revision": 2, "state": "completed",
                         "remaining_sec_when_paused": 0})
    assert done["state"] == "completed" and done["revision"] == 3
    with pytest.raises(lease.Conflict):
        store.update({"device_id": "pc", "session_id": S1, "revision": 3, "state": "running", "ends_at_ms": 1})
    with pytest.raises(lease.Conflict):
        claim(store, "phone")   # a completed session is not claimed again
    assert claim(store, "phone", session=S2)["revision"] == 4   # a new one continues the counter


@pytest.mark.parametrize("body, why", [
    ({"device_id": "", "session_id": S1, "task_id": TASK, "state": "paused", "remaining_sec_when_paused": 1},
     "device_id"),
    ({"device_id": "pc", "session_id": "nope", "task_id": TASK, "state": "paused", "remaining_sec_when_paused": 1},
     "session_id"),
    ({"device_id": "pc", "session_id": S1, "task_id": TASK, "state": "running"}, "ends_at_ms"),
    ({"device_id": "pc", "session_id": S1, "task_id": TASK, "state": "completed"}, "running or paused"),
])
def test_a_body_it_cannot_read_is_refused(store, body, why):
    with pytest.raises(lease.BadRequest, match=why):
        store.claim(body)


# --- the file ---

def test_the_revision_never_goes_back_across_a_restart(tmp_path, clock):
    first = lease.LeaseStore(tmp_path, clock)
    claim(first, "pc")
    first.update({"device_id": "pc", "session_id": S1, "revision": 1, "state": "completed",
                  "remaining_sec_when_paused": 0})
    again = lease.LeaseStore(tmp_path, clock)
    assert again.revision == 2 and again.lease["state"] == "completed"
    assert claim(again, "phone", session=S2)["revision"] == 3


def test_a_newer_or_broken_file_is_refused_and_left_as_it_is(tmp_path, clock):
    path = tmp_path / lease.LEASE_FILE
    for raw in ('{"v": 2, "revision": 9}', "{broken"):
        path.write_text(raw, encoding="utf-8")
        with pytest.raises(lease.LeaseStateError):
            lease.LeaseStore(tmp_path, clock)
        assert path.read_text(encoding="utf-8") == raw


def test_keys_it_does_not_know_are_kept(tmp_path, clock):
    path = tmp_path / lease.LEASE_FILE
    path.write_text(json.dumps({"v": 1, "revision": 4, "lease": None, "grants": [], "counted": {},
                                "note": "a later writer's"}), encoding="utf-8")
    store = lease.LeaseStore(tmp_path, clock)
    assert claim(store, "pc")["revision"] == 5
    assert json.loads(path.read_text(encoding="utf-8"))["note"] == "a later writer's"


def test_the_older_and_newer_v1_files_are_read_and_continued(tmp_path):
    assert [f.name for f in old_formats("session-lease")] == ["older.json"]
    for name in ("older.json", "newer.json"):
        folder = tmp_path / name
        folder.mkdir()
        shutil.copy(FIXTURES / "formats" / "session-lease" / "v1" / name, folder / lease.LEASE_FILE)
        clock = Clock(1_767_258_900_000)   # 15 minutes in: the phone's paused lease, expired
        store = lease.LeaseStore(folder, clock)
        assert store.revision == 7 and store.lease["holder_device_id"] == "phone-orchard"
        # the PC's counted ten minutes stay counted; the phone resumes at the next revision
        assert store.count(event("pc-orchard", T0, T0 + 12 * MIN))["minutes"] == 0
        resumed = store.update({"device_id": "phone-orchard", "session_id": "019378a0-3000-7000-8000-0000000000b1",
                                "revision": 7, "state": "running", "ends_at_ms": clock() + 9 * MIN})
        assert resumed["revision"] == 8
        saved = json.loads((folder / lease.LEASE_FILE).read_text(encoding="utf-8"))
        assert saved["revision"] == 8 and ("people" in saved) == (name == "newer.json")


# --- the count ---

def test_minutes_another_device_held_are_not_counted(store, clock):
    first = claim(store, "pc")
    clock.advance(10 * MIN)
    store.claim({"device_id": "phone", "session_id": S1, "task_id": TASK, "revision": first["revision"]})
    # the PC noticed 40 s late and claims 11 minutes
    pc = store.count(event("pc", T0, T0 + 10 * MIN + 40_000, minutes=11))
    assert pc == {"minutes": 10, "claimed": 11, "trimmed_ms": 40_000, "replay": False}
    clock.advance(15 * MIN)
    phone = store.count(event("phone", T0 + 10 * MIN, clock()))
    assert phone["minutes"] == 15 and phone["trimmed_ms"] == 0


def test_a_replay_counts_what_it_counted_and_an_overlap_counts_once(store, clock):
    one = event("pc", T0, T0 + 20 * MIN, eid="019378a0-3000-7000-8000-000000000001")
    assert store.count(one)["minutes"] == 20
    assert store.count(one) == {"minutes": 20, "claimed": 20, "trimmed_ms": 0, "replay": True}
    overlapping = event("pc", T0 + 10 * MIN, T0 + 30 * MIN)
    assert store.count(overlapping)["minutes"] == 10


def test_the_count_never_exceeds_what_the_device_claims(store):
    assert store.count(event("pc", T0, T0 + 30 * MIN, minutes=12))["minutes"] == 12


def test_random_takeovers_never_count_an_instant_twice(tmp_path):
    """Two to three devices, random takeovers, late notices and a device claiming the whole session: the spans
    counted are disjoint, so their minutes add up to no more than the session's own (give or take the rounding)."""
    rng = random.Random(7)
    for run in range(40):
        clock = Clock(T0)
        store = lease.LeaseStore(tmp_path / str(run), clock)
        devices = ["pc", "phone", "tablet"][: rng.randint(2, 3)]
        holder, cur = devices[0], claim(store, devices[0])
        since = {holder: clock()}
        events = []
        for _ in range(rng.randint(1, 6)):
            clock.advance(rng.randint(1, 15) * MIN)
            other = rng.choice([d for d in devices if d != holder])
            cur = store.claim({"device_id": other, "session_id": S1, "task_id": TASK, "revision": cur["revision"]})
            late = rng.randint(0, 3) * MIN   # the old holder learns it late and claims that too
            events.append(event(holder, since[holder], clock() + late))
            since[other], holder = clock(), other
        clock.advance(rng.randint(1, 15) * MIN)
        events.append(event(holder, since[holder], clock()))
        events.append(event(rng.choice(devices), T0, clock()))   # a device claiming the whole session
        rng.shuffle(events)
        for e in events:
            store.count(e)
        spans = sorted(s for c in store.counted.values() for s in c["spans"])
        for (_, hi), (lo, _) in itertools.pairwise(spans):
            assert hi <= lo
        assert sum(c["minutes"] for c in store.counted.values()) <= round((clock() - T0) / MIN) + len(events)


# --- the routes, the stream and RISK-03 end to end ---

@pytest.fixture
def running(tmp_path, monkeypatch, clock):
    queue, ledger = tmp_path / "queue.json", tmp_path / "ledger.jsonl"
    shutil.copy(FIXTURES / "queue" / "all.json", queue)
    monkeypatch.setenv("FAKE_QUEUE", str(queue))
    monkeypatch.setenv("FAKE_LEDGER", str(ledger))
    for name in ("FAKE_SLEEP", "FAKE_OLD", "FAKE_QUEUE_EXIT"):
        monkeypatch.delenv(name, raising=False)
    conn = connector.Connector(FAKE, tmp_path / "state", now_ms=clock)
    httpd = server.serve(conn, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield {"conn": conn, "port": httpd.server_address[1], "ledger": ledger, "clock": clock}
    conn.stop()
    httpd.shutdown()
    httpd.server_close()


def ledger(env):
    p = env["ledger"]
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def test_the_routes_answer_the_lease_and_409_with_the_current_one(running):
    pc = Device("pc", running["port"], running["clock"])
    status, view = pc.call("GET", "/api/lease")
    assert status == 200 and view["lease"] is None and view["now_ms"] == T0
    pc.start(TASK, 25)
    phone = Device("phone", running["port"], running["clock"])
    status, body = phone.call("POST", "/api/lease/claim", {"device_id": "phone", "session_id": S2, "task_id": TASK,
                                                           "state": "paused", "remaining_sec_when_paused": 60})
    assert status == 409 and body["conflict"] == "held" and body["lease"]["holder_device_id"] == "pc"
    status, body = phone.call("POST", "/api/lease/claim", {"device_id": "phone"})
    assert status == 422 and body["code"] == contracts.SCHEMA_MISMATCH
    status, body = phone.call("POST", "/api/lease/nope", {})
    assert status == 404


def test_the_event_stream_sends_the_lease_at_connect_and_at_each_change(running):
    c = http.client.HTTPConnection("127.0.0.1", running["port"], timeout=10)
    c.request("GET", "/api/lease/events")
    r = c.getresponse()
    assert r.status == 200 and r.getheader("Content-Type").startswith("text/event-stream")

    def next_event():
        lines = []
        while True:
            line = r.fp.readline().decode("utf-8").rstrip("\n")
            if line == "" and lines:
                return lines
            if line and not line.startswith(":"):
                lines.append(line)

    first = next_event()
    assert first[0] == "event: lease" and json.loads(first[1][len("data: "):])["lease"] is None
    Device("pc", running["port"], running["clock"]).start(TASK, 25)
    second = json.loads(next_event()[1][len("data: "):])
    assert second["lease"]["holder_device_id"] == "pc" and second["lease"]["revision"] == 1
    c.close()


def heartbeats(clock, minutes, *devices):
    """``minutes`` of time, each device beating every 15 s."""
    for _ in range(minutes * 4):
        clock.advance(lease.HEARTBEAT_MS)
        for d in devices:
            d.tick()


def test_risk_03_pc_then_phone_then_airplane_mode_counts_each_minute_once(running):
    clock, port = running["clock"], running["port"]
    pc, phone = Device("pc", port, clock), Device("phone", port, clock)
    pc.start(TASK, 25)                                   # 0: the session starts on the PC
    heartbeats(clock, 10, pc)
    status, _ = phone.take_over()                        # 10: « Reprendre ici » on the phone
    assert status == 200
    heartbeats(clock, 2, pc, phone)                      # the PC learns it at its next heartbeat, cuts its segment
    assert not pc.holding and len(pc.outbox) == 0 and pc.answers[0]["minutes"] == 10
    phone.go_offline()                                   # 12: airplane mode, the timer goes on
    heartbeats(clock, 13, pc, phone)                     # the lease expires on the server; nobody claims it
    phone.complete()                                     # 25: the session ends offline, in the outbox
    assert phone.outbox and phone.pending_update
    clock.advance(5 * MIN)
    phone.come_back()                                    # 30: the network back, the outbox flushed
    assert not phone.outbox and phone.answers[-1]["minutes"] == 15
    lines = ledger(running)
    assert sum(x["minutes"] for x in lines) == 25 and len(lines) == 2
    assert [x["device"] for x in lines] == ["pc", "phone"]
    assert all("minutes_claimed" not in x for x in lines)
    for d in (pc, phone):
        assert d.revisions == sorted(set(d.revisions))   # strictly increasing as each device saw it


def test_risk_03_the_pc_takes_back_an_expired_lease_while_the_phone_is_offline(running):
    clock, port = running["clock"], running["port"]
    pc, phone = Device("pc", port, clock), Device("phone", port, clock)
    pc.start(TASK, 25)
    heartbeats(clock, 10, pc)
    phone.take_over()                                    # 10
    heartbeats(clock, 2, pc, phone)
    phone.go_offline()                                   # 12
    heartbeats(clock, 1, pc, phone)                      # 13: 45 s without a heartbeat, the lease expired
    status, _ = pc.take_over()                           # the PC takes it back
    assert status == 200
    heartbeats(clock, 12, pc, phone)
    pc.complete()                                        # 25 on the PC
    phone.complete()                                     # 25 on the phone too, offline: it claims 15 minutes
    clock.advance(5 * MIN)
    phone.come_back()                                    # its update refused (409), its segment trimmed to 10-13
    assert phone.answers[-1]["minutes"] == 3 and phone.answers[-1]["minutes_claimed"] == 15
    lines = ledger(running)
    assert sorted((x["device"], x["minutes"]) for x in lines) == [("pc", 10), ("pc", 12), ("phone", 3)]
    assert sum(x["minutes"] for x in lines) == 25
    phone_line = next(x for x in lines if x["device"] == "phone")
    assert phone_line["minutes_claimed"] == 15


def test_a_replayed_outcome_counts_nothing_more(running):
    clock, port = running["clock"], running["port"]
    pc = Device("pc", port, clock)
    pc.start(TASK, 25)
    heartbeats(clock, 25, pc)
    pc._segment("completed")
    sent = dict(pc.outbox[0])
    pc.flush()
    status, again = pc.call("POST", "/api/outcomes", sent)
    assert status == 200 and again["code"] == contracts.DUPLICATE_EVENT_IGNORED and again["minutes"] == 25
    assert [x["minutes"] for x in ledger(running)] == [25]
