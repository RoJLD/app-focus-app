"""Who may call the connector (src/focus_connector/access.py): the network profile, the device pairing, the refusals
of the server, and RISK-03 again with the phone through the entry proxy's path (a paired device's cookie)."""

import http.client
import json
import shutil
import sys
import threading
from pathlib import Path

import pytest
from conftest import FIXTURES
from devices import MIN, Clock, Device
from test_lease import T0, TASK, heartbeats, ledger

from focus_connector import access, cli, connector, contracts, server

FAKE = [sys.executable, str(Path(__file__).with_name("fake_brain.py"))]
ORIGIN = "https://focus.entry.example.test"
VIA = "pc-orchard.tailnet.test:8765"


# --- the profile ---

def test_no_profile_file_is_the_local_profile(tmp_path):
    p = access.load_profile(tmp_path)
    assert not p.network and p.remote_hosts() == set()


def test_the_network_profile_names_its_origin_and_via(tmp_path):
    (tmp_path / access.PROFILE_FILE).write_text(json.dumps(
        {"v": 1, "profile": "network", "origin": ORIGIN + "/", "via": VIA, "entry": True}), encoding="utf-8")
    p = access.load_profile(tmp_path)
    assert p.network and p.origin == ORIGIN and p.remote_hosts() == {VIA, "focus.entry.example.test"}
    assert access.load_profile(tmp_path, via="other.test:1").via == "other.test:1"


@pytest.mark.parametrize("data, why", [
    ({"v": 2, "profile": "network", "origin": ORIGIN}, "newer"),
    ({"profile": "network", "origin": "http://focus.example.test"}, "https origin"),
    ({"profile": "cloud"}, "neither local nor network"),
])
def test_a_profile_it_cannot_follow_is_refused(tmp_path, data, why):
    (tmp_path / access.PROFILE_FILE).write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(access.ProfileError, match=why):
        access.load_profile(tmp_path)


# --- the pairing ---

@pytest.fixture
def clock():
    return Clock(T0)


@pytest.fixture
def store(tmp_path, clock):
    return access.DeviceStore(tmp_path, clock)


def test_a_code_pairs_one_device_once_and_only_its_hash_is_kept(store, tmp_path):
    made = store.new_code()
    assert len(made["code"]) == 9 and made["code"][4] == "-"
    device_id, token = store.pair(made["code"].lower().replace("-", " "), "Téléphone")
    assert device_id.startswith("dev-") and store.device(token)[0] == device_id
    raw = (tmp_path / access.DEVICES_FILE).read_text(encoding="utf-8")
    assert token not in raw and made["code"].replace("-", "") not in raw
    with pytest.raises(access.AccessError) as again:
        store.pair(made["code"], "another")
    assert again.value.status == 401


def test_a_code_expires_after_ten_minutes(store, clock):
    made = store.new_code()
    clock.advance(access.CODE_TTL_MS + 1)
    with pytest.raises(access.AccessError):
        store.pair(made["code"], "late")


def test_five_wrong_codes_burn_the_pending_ones_and_tries_are_capped_by_the_hour(store, clock):
    made = store.new_code()
    for _ in range(access.WRONG_MAX):
        with pytest.raises(access.AccessError):
            store.pair("0000-0000", "guess")
    with pytest.raises(access.AccessError):
        store.pair(made["code"], "too late: burned")
    for _ in range(access.TRIES_PER_HOUR - access.WRONG_MAX - 1):
        with pytest.raises(access.AccessError):
            store.pair("0000-0000", "guess")
    fresh = store.new_code()
    with pytest.raises(access.AccessError) as capped:
        store.pair(fresh["code"], "the right one, but too many tries")
    assert capped.value.status == 429
    clock.advance(access.HOUR_MS)
    assert store.pair(store.new_code()["code"], "an hour later")[0].startswith("dev-")


def test_the_server_sees_what_the_command_line_did(tmp_path, clock):
    served, cmdline = access.DeviceStore(tmp_path, clock), access.DeviceStore(tmp_path, clock)
    code = cmdline.new_code()["code"]
    device_id, token = served.pair(code, "phone")
    assert cmdline.revoke(device_id)
    assert served.device(token) is None


def test_a_broken_store_pairs_nobody_and_is_left_as_it_is(tmp_path, clock):
    path = tmp_path / access.DEVICES_FILE
    path.write_text("{broken", encoding="utf-8")
    store = access.DeviceStore(tmp_path, clock)
    assert store.error and store.device("anything") is None
    with pytest.raises(access.AccessError):
        store.new_code()
    assert path.read_text(encoding="utf-8") == "{broken"


# --- the server ---

@pytest.fixture
def running(tmp_path, monkeypatch, clock):
    queue, ledger_file = tmp_path / "queue.json", tmp_path / "ledger.jsonl"
    shutil.copy(FIXTURES / "queue" / "all.json", queue)
    monkeypatch.setenv("FAKE_QUEUE", str(queue))
    monkeypatch.setenv("FAKE_LEDGER", str(ledger_file))
    for name in ("FAKE_SLEEP", "FAKE_OLD", "FAKE_QUEUE_EXIT"):
        monkeypatch.delenv(name, raising=False)
    state = tmp_path / "state"
    conn = connector.Connector(FAKE, state, now_ms=clock)
    profile = access.Profile("network", ORIGIN, VIA)
    devices = access.DeviceStore(state, clock)
    httpd = server.serve(conn, 0, profile, devices)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield {"conn": conn, "port": httpd.server_address[1], "ledger": ledger_file, "clock": clock, "devices": devices}
    conn.stop()
    httpd.shutdown()
    httpd.server_close()


def call(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = None if body is None else json.dumps(body).encode("utf-8")
    c.request(method, path, body=data, headers={"Content-Type": "application/json", **(headers or {})})
    r = c.getresponse()
    raw = r.read()
    c.close()
    try:
        return r.status, json.loads(raw), r.getheader("Set-Cookie")
    except ValueError:
        return r.status, raw, r.getheader("Set-Cookie")


REMOTE = {"Host": VIA, "X-Forwarded-For": "100.64.0.7"}
WRITE = {**REMOTE, "Origin": ORIGIN}


def paired(env, name="Téléphone"):
    status, made, _ = call(env["port"], "POST", "/api/pair/new", {})
    assert status == 200 and made["origin"] == ORIGIN
    status, body, cookie = call(env["port"], "POST", "/api/pair", {"code": made["code"], "name": name}, WRITE)
    assert status == 200, body
    return body["device_id"], cookie.split(";")[0]


def test_an_unpaired_device_gets_the_shell_and_the_pairing_only(running):
    port = running["port"]
    assert call(port, "GET", "/", headers=REMOTE)[0] == 200
    status, me, _ = call(port, "GET", "/api/me", headers=REMOTE)
    assert status == 200 and me["paired"] is False and me["local"] is False
    for path in ("/api/tasks", "/api/lease", "/api/health", "/api/lease/events"):
        status, body, _ = call(port, "GET", path, headers=REMOTE)
        assert status == 401 and body["code"] == contracts.AUTH_EXPIRED, path


def test_pairing_sets_a_strict_cookie_that_opens_the_api(running):
    port = running["port"]
    device_id, cookie = paired(running)
    _, _, raw = call(port, "POST", "/api/pair", {"code": "x"}, WRITE)   # (a wrong code sets no cookie)
    assert raw is None
    status, me, _ = call(port, "GET", "/api/me", headers={**REMOTE, "Cookie": cookie})
    assert me["paired"] and me["device_id"] == device_id and me["name"] == "Téléphone"
    status, view, _ = call(port, "GET", "/api/lease", headers={**REMOTE, "Cookie": cookie})
    assert status == 200 and view["lease"] is None


def test_the_cookie_is_httponly_secure_and_strict(running):
    _, made, _ = call(running["port"], "POST", "/api/pair/new", {})
    _, _, cookie = call(running["port"], "POST", "/api/pair", {"code": made["code"], "name": "x"}, WRITE)
    flags = {f.strip() for f in cookie.split(";")[1:]}
    assert {"HttpOnly", "Secure", "SameSite=Strict", "Path=/"} <= flags


@pytest.mark.parametrize("headers, path, why", [
    ({"Host": "evil.example.test", "Origin": ORIGIN}, "/api/pair", "foreign host"),
    ({"Host": "127.0.0.1:{port}", "X-Forwarded-For": "1.2.3.4"}, "/api/pair/new", "a forwarded loopback host"),
    (REMOTE, "/api/pair", "a remote write without Origin"),
    ({**REMOTE, "Origin": "https://evil.example.test"}, "/api/pair", "another site's origin"),
    (WRITE, "/api/pair/new", "the PC's own route from a device"),
])
def test_refusals(running, headers, path, why):
    headers = {k: v.format(port=running["port"]) for k, v in headers.items()}
    status, body, _ = call(running["port"], "POST", path, {"code": "x"}, headers)
    assert status == 403 and body["code"] == contracts.AUTH_EXPIRED, why


def test_a_device_acts_under_its_own_id_only_and_a_revoked_one_is_out(running):
    port = running["port"]
    device_id, cookie = paired(running)
    headers = {**WRITE, "Cookie": cookie}
    body = {"device_id": "pc", "session_id": "019378a0-3000-7000-8000-0000000000a1", "task_id": TASK,
            "state": "paused", "remaining_sec_when_paused": 60}
    assert call(port, "POST", "/api/lease/claim", body, headers)[0] == 403
    assert call(port, "POST", "/api/lease/claim", {**body, "device_id": device_id}, headers)[0] == 200
    assert running["devices"].revoke(device_id)
    assert call(port, "GET", "/api/lease", headers={**REMOTE, "Cookie": cookie})[0] == 401


def test_risk_03_with_the_phone_through_the_entry_proxy(running):
    clock, port = running["clock"], running["port"]
    device_id, cookie = paired(running)
    pc = Device("pc", port, clock)
    phone = Device(device_id, port, clock, headers={**WRITE, "Cookie": cookie})
    pc.start(TASK, 25)
    heartbeats(clock, 10, pc)
    assert phone.take_over()[0] == 200
    heartbeats(clock, 2, pc, phone)
    phone.go_offline()
    heartbeats(clock, 13, pc, phone)
    phone.complete()
    clock.advance(5 * MIN)
    phone.come_back()
    lines = ledger(running)
    assert [(x["device"], x["minutes"]) for x in lines] == [("pc", 10), (device_id, 15)]


def test_stop_is_the_pcs_own_call(tmp_path, monkeypatch, clock):
    monkeypatch.setenv("FAKE_QUEUE", str(FIXTURES / "queue" / "all.json"))
    conn = connector.Connector(FAKE, tmp_path, now_ms=clock)
    httpd = server.serve(conn, 0, access.Profile("network", ORIGIN, VIA))
    port = httpd.server_address[1]
    done = threading.Event()
    threading.Thread(target=lambda: (httpd.serve_forever(), done.set()), daemon=True).start()
    assert call(port, "POST", "/api/shutdown", {}, WRITE)[0] == 403        # never from a device
    assert cli.main(["stop", "--port", str(port)]) == 0
    assert done.wait(10)
    httpd.server_close()
    conn.stop()
    assert cli.main(["stop", "--port", str(port)]) == 0                   # nothing answers: already stopped


# --- the command line ---

def test_pair_and_devices_on_the_command_line(tmp_path, capsys):
    state = str(tmp_path)
    assert cli.main(["pair", "--state", state]) == 0
    code = capsys.readouterr().out.split("pairing code: ")[1].split()[0]
    store = access.DeviceStore(tmp_path, lambda: T0 + 1)
    device_id, _ = store.pair(code, "phone")
    assert cli.main(["devices", "--state", state]) == 0
    assert device_id in capsys.readouterr().out
    assert cli.main(["devices", "revoke", device_id, "--state", state]) == 0
    assert cli.main(["devices", "revoke", device_id, "--state", state]) == 1
