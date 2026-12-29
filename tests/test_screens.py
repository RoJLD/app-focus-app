"""The screens described as files (screens/): each sheet holds together, and the sheets, taken together, name every
button and every field written in the page's HTML, and only addresses the server answers. One added there without its
sheet fails here. A button the script draws is only known when DRAWN lists it."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / "src" / "focus_connector" / "web" / "index.html").read_text(encoding="utf-8")
SERVER = (ROOT / "src" / "focus_connector" / "server.py").read_text(encoding="utf-8")
SHEETS = {p.name: json.loads(p.read_text(encoding="utf-8")) for p in sorted((ROOT / "screens").glob("*.screen.json"))}
JOURNEYS = json.loads((ROOT / "screens" / "parcours.json").read_text(encoding="utf-8"))
SCREENS = {f"{s['app']}.{s['id']}": s for s in SHEETS.values()}

# What the page draws by its script rather than in its HTML, as the sheets write it: the line of the script that
# draws it, so that the entry goes with it.
DRAWN = {
    ".task-item": 'onclick: () => selectTask(task.task_id)',
    "=Compris": 'text: "Compris", onclick',
    "=Échanger": 'onclick: () => redeem(r.id), text: "Échanger"',
    "=×": 'onclick: () => removeReward(r.id), text: "×"',
    "entry-id=*": "btn.dataset.entryId = e.entryId",
}
# The page's own background work: no button calls these, no sheet has to.
BACKGROUND = {"POST /api/lease/heartbeat"}


def pieces(sheet):
    return {**sheet["page"]["panels"], **{a["id"]: a for a in sheet["page"]["actions"]}}


def html_buttons():
    body = PAGE[PAGE.index("<body>"):PAGE.index("<script>")]
    found = {"rating=*"} if "data-rating=" in body else set()
    forms = re.findall(r'<form id="(\w+)".*?</form>', body, re.S)
    without_forms = re.sub(r"<form .*?</form>", "", body, flags=re.S)
    found |= {f"#{i}" for i in re.findall(r'<button\b[^>]*? id="(\w+)"', without_forms)}
    found |= {f"#{i}" for i in re.findall(r'<a\b[^>]*? id="(\w+)"', without_forms)}
    return found | {f"#{i}" for i in forms}


def html_fields():
    return {f"#{i}" for i in re.findall(r'<(?:input|select|textarea)\b[^>]*? id="(\w+)"', PAGE)}


def named_buttons(sheet):
    return {b for act in sheet["acts"].values() for b in [*act.get("buttons", []), *act.get("saves", {})]}


def saved_fields(sheet):
    return [(field, into) for act in sheet["acts"].values() for fields in act.get("saves", {}).values()
            for field, into in fields.items()]


def page_calls():
    """The addresses the page's script calls, as « METHOD /api/path »."""
    found = {f"GET /api{p}" for p in re.findall(r'EventSource\(`\$\{API\}(/[\w/]+)', PAGE)}
    for name, path, rest in re.findall(r'\b(callApi|postJson|leaseCall)\([`"](/[\w/]+)[^`"]*[`"](\)|,)', PAGE):
        write = name == "postJson" or (name == "leaseCall" and rest == ",")
        write = write or f'callApi("{path}", {{\n              method: "POST"' in PAGE
        found.add(f"{'POST' if write else 'GET'} /api{path}")
    return found


@pytest.mark.parametrize("name", SHEETS)
def test_a_sheet_holds_together(name):
    sheet = SHEETS[name]
    assert sheet["v"] == 0 and sheet["app"] == "focus" and name == f"{sheet['id']}.screen.json"
    assert sheet["question"] and sheet["for"] and sheet["states"] and sheet["open"]["address"] == "/"
    assert set(sheet["acts"]) <= set(pieces(sheet))
    assert {a["id"] for a in sheet["page"]["actions"]} <= set(sheet["acts"])
    for act in sheet["acts"].values():
        assert act["leads_to"] == "same" or act["leads_to"] in SCREENS
        assert act.get("calls") or act.get("on_device") or act["leads_to"] != "same"


@pytest.mark.parametrize("name", SHEETS)
def test_what_a_button_saves_is_a_field_of_a_form(name):
    panels = SHEETS[name]["page"]["panels"]
    fields = {f"{pid}.{f}" for pid, p in panels.items() if p["kind"] == "form" for f in p["schema"]["properties"]}
    saved = {into for _, into in saved_fields(SHEETS[name])}
    assert saved == fields


def test_the_sheets_name_every_button_of_the_page_and_no_other():
    for button, line in DRAWN.items():
        assert line in PAGE, button
    assert set().union(*map(named_buttons, SHEETS.values())) == html_buttons() | set(DRAWN)


def test_the_sheets_name_every_field_of_the_page_and_no_other():
    assert {field for s in SHEETS.values() for field, _ in saved_fields(s)} == html_fields()


def test_the_sheets_name_every_address_the_page_calls_and_the_server_answers_them():
    named = {c for s in SHEETS.values() for c in s["loads"]} | {
        c for s in SHEETS.values() for a in s["acts"].values() for c in a.get("calls", [])}
    assert named == page_calls() - BACKGROUND
    assert page_calls() >= BACKGROUND
    reads, writes = SERVER.split("def do_POST")
    for call in named:
        method, path = call.split(" ")
        assert f'"{path}"' in (reads if method == "GET" else SERVER), call


def test_the_journeys_go_from_one_screen_to_the_next_through_a_piece_that_leads_there():
    seen = set()
    for journey in JOURNEYS["journeys"]:
        steps = journey["steps"]
        for step, after in zip(steps, [*steps[1:], None]):
            seen.add(step["screen"])
            sheet = SCREENS[step["screen"]]
            if "by" not in step:
                continue                 # a look, or a change of device: nothing is touched
            to = sheet["acts"][step["by"]]["leads_to"]
            if after:
                assert after["screen"] == (step["screen"] if to == "same" else to), (journey["id"], step)
    assert seen == set(SCREENS)
