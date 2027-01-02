"""The page's session logic, run by node on the functions as the page has them: another task opened while the server is
still answering for the first one, a card's rating that waits for a session, a reward deleted at the second press."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = (Path(__file__).resolve().parents[1] / "src" / "focus_connector" / "web" / "index.html").read_text(encoding="utf-8")
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node runs the page's functions")

FAKES = """
const state = { deviceId: "pc", paired: true, isOffline: false, pending: null, leaseLocal: false, seenRevision: null,
  lease: null, rewards: [], rewardToDrop: null, former: [] };
const calls = [], bodies = [], stored = {};
let answer, fail;                             // ends the call in flight
const leaseCall = (path, body) => { bodies.push(body); calls.push([path, body && body.session_id]); return new Promise((r, no) => { answer = r; fail = no; }); };
let adopt = lease => { if (state.pending) state.lease.revision = lease.revision; else state.lease = lease; };
const renderAll = () => {}, renderRewards = () => {};
let persistLease = () => {};
const store = { set: (k, v) => { stored[k] = v; } };
const document = { querySelector: () => null };
const settle = () => new Promise(r => setImmediate(r));
const own = (session_id, more) => ({ session_id, holder_device_id: "pc", revision: 1, state: "running", ...more });
"""


def function(name):
    return re.search(rf"^    (?:async )?function {name}\(.*?^    }}$", PAGE, re.S | re.M).group(0)


def run(names, script, before=""):
    fakes = FAKES if "adopt" not in names else re.sub(r"^let adopt = .*\n", "", FAKES, flags=re.M)
    code = "\n".join([fakes, before, *map(function, names), f"(async () => {{{script}}})();"])
    done = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_another_task_opened_during_the_pause_s_call_stays_the_one_shown():
    out = run(["isHeldLocally", "syncLease"], """
      state.lease = own("a"); state.pending = { state: "paused" };
      syncLease();
      state.lease = own("b", { state: "paused" }); state.leaseLocal = true; state.pending = null;   // another task
      answer({ status: 200, body: { lease: own("a", { state: "paused", revision: 2 }) } });
      await settle(); await settle();
      const shown = state.lease.session_id;
      answer({ status: 200, body: { lease: own("b", { state: "paused", revision: 3 }) } });
      await settle(); await settle();
      console.log(JSON.stringify({ shown, calls, end: state.lease.session_id, local: state.leaseLocal }));
      process.exit(0);
    """, "let syncing = false;")
    assert out == {"shown": "b", "calls": [["/lease/update", "a"], ["/lease/claim", "b"]], "end": "b", "local": False}


def test_a_newer_change_made_during_the_call_is_sent_too():
    out = run(["isHeldLocally", "syncLease"], """
      state.lease = own("a"); state.pending = { state: "paused" };
      syncLease();
      state.pending = { state: "running" };
      answer({ status: 200, body: { lease: own("a", { revision: 2 }) } });
      await settle(); await settle();
      answer({ status: 200, body: { lease: own("a", { revision: 3 }) } });
      await settle(); await settle();
      console.log(JSON.stringify([calls.length, state.pending, state.lease.revision]));
      process.exit(0);
    """, "let syncing = false;")
    assert out == [2, None, 3]


def test_a_card_is_rated_in_a_session_only():
    assert run(["isHeldLocally", "canRateCards"], """
      const can = lease => { state.lease = lease; return canRateCards(); };
      console.log(JSON.stringify([null, own("a"), own("a", { state: "paused" }), own("a", { state: "completed" }),
        own("a", { holder_device_id: "phone" })].map(can)));
    """) == [False, True, True, False, False]


def test_a_pause_made_while_the_session_is_claimed_is_kept_and_sent():
    out = run(["isHeldLocally", "syncLease"], """
      state.lease = own("a", { ends_at_ms: 9000, remaining_sec_when_paused: null }); state.leaseLocal = true;
      syncLease();
      Object.assign(state.lease, { state: "paused", ends_at_ms: null, remaining_sec_when_paused: 60 });   // « Pause »
      answer({ status: 200, body: { lease: own("a", { ends_at_ms: 9000, remaining_sec_when_paused: null, revision: 2 }) } });
      await settle(); await settle();
      const kept = state.pending;
      answer({ status: 200, body: { lease: own("a", { state: "paused", revision: 3 }) } });
      await settle(); await settle();
      console.log(JSON.stringify([kept, calls.map(c => c[0]), state.pending, state.leaseLocal]));
      process.exit(0);
    """, "let syncing = false;")
    assert out == [{"state": "paused", "ends_at_ms": None, "remaining_sec_when_paused": 60},
                   ["/lease/claim", "/lease/update"], None, False]


def test_a_state_the_server_missed_is_sent_after_a_lost_answer():
    script = """
      state.lease = own("a", LOCAL); state.leaseLocal = true;
      syncLease();
      answer({ status: 200, body: { lease: own("a", { ends_at_ms: 9000, revision: 2 }) } });    // the claim it did receive
      await settle(); await settle();
      const shown = state.lease.state;
      answer({ status: 200, body: { lease: own("a", { ...LOCAL, revision: 3 }) } });
      await settle(); await settle();
      console.log(JSON.stringify([shown, calls.map(c => c[0]), state.pending]));
      process.exit(0);
    """
    paused = '{ state: "paused", ends_at_ms: null, remaining_sec_when_paused: 60 }'
    done = '{ state: "completed", ends_at_ms: null, remaining_sec_when_paused: 0 }'
    before = "let syncing = false;"
    assert run(["isHeldLocally", "syncLease"], script.replace("LOCAL", paused), before) == ["paused", ["/lease/claim", "/lease/update"], None]
    assert run(["isHeldLocally", "syncLease"], script.replace("LOCAL", done), before) == ["completed", ["/lease", "/lease/update"], None]


def test_a_card_rated_in_a_pause_leaves_with_its_task():
    fakes = """
      const sent = [];
      state.session = { segmentStartedAtMs: null, cardResults: [{ card_id: "c1" }] };
      const isHeldLocally = () => true, getTask = id => ({ task_id: id }), pauseSession = () => {};
      const emitSegment = outcome => sent.push([outcome, state.lease.task_id, state.session.cardResults.splice(0).length]);
      const newSession = task => { state.lease = own("b", { task_id: task.task_id }); };
      state.lease = own("a", { task_id: "t1", state: "paused" });
    """
    assert run(["selectTask"], 'selectTask("t2"); console.log(JSON.stringify(sent));', fakes) == [["paused", "t1", 1]]


def test_a_reward_goes_at_the_second_press_not_at_a_double_click():
    assert run(["removeReward"], """
      let at = 1000;
      Date.now = () => at;
      state.rewards = [{ id: "x" }, { id: "y" }];
      const left = () => state.rewards.map(r => r.id).join("");
      const seen = [];
      for (const [id, wait] of [["x", 900], ["y", 900], ["y", 150], ["y", 900]]) { at += wait; removeReward(id); seen.push(left()); }
      console.log(JSON.stringify([seen, stored.rewards]));
      process.exit(0);
    """, "let dropRewardTimer = null, rewardAskedAt = 0;") == [["xy", "xy", "xy", "x"], [{"id": "x"}]]


def test_a_late_reading_of_the_lease_does_not_bring_the_former_task_back():
    assert run(["refreshLease"], """
      const syncLease = () => {};
      state.lease = own("a");
      refreshLease();
      const late = answer;
      state.lease = own("b", { revision: 2 });        // another task, its claim already answered
      late({ status: 200, body: { lease: own("a") } });
      await settle(); await settle();
      const kept = state.lease.session_id;
      refreshLease();
      answer({ status: 200, body: { lease: own("c", { revision: 3 }) } });    // nothing moved here: it is the news
      await settle(); await settle();
      console.log(JSON.stringify([kept, state.lease.session_id]));
      process.exit(0);
    """) == ["b", "c"]


def test_the_claim_and_the_heartbeat_of_a_former_session_are_not_adopted():
    out = run(["isHeldLocally", "syncLease", "heartbeat"], """
      state.lease = own("a"); state.leaseLocal = true;
      syncLease();
      const claim = answer;
      state.lease = own("b");
      claim({ status: 200, body: { lease: own("a") } });
      await settle(); await settle();
      const afterClaim = state.lease.session_id;
      answer({ status: 200, body: { lease: own("b") } });
      await settle(); await settle();
      heartbeat();
      const beat = answer;
      state.lease = own("c");
      beat({ status: 409, body: { lease: own("b") } });
      await settle(); await settle();
      console.log(JSON.stringify([afterClaim, state.lease.session_id]));
      process.exit(0);
    """, "let syncing = false; const eventsUp = true;")
    assert out == ["b", "c"]


# The revision cards, on stand-ins of the page's elements.
CARDS = """
const nodes = {};
const node = () => { const n = { textContent: "", disabled: false, hidden: false }; n.classList = {
  add: () => { n.hidden = true; }, remove: () => { n.hidden = false; }, toggle: (_, on) => { n.hidden = on; } }; return n; };
const $ = id => nodes[id] || (nodes[id] = node());
const ratings = [Object.assign(node(), { dataset: { rating: "3" } })];
document.querySelectorAll = () => ratings;
const now = () => 0;
const deck = ids => ({ task_id: "t", source: "academy", academy_deck: { cards: ids.map(i => ({ card_id: i, prompt: i, answer: `answer ${i}` })) } });
let task = deck(["c1", "c2", "c3"]);
const activeTask = () => task;
const lease = more => own("a", { task_id: "t", expires_at_ms: 1, ...more });
state.session = { ratedCards: [], cardResults: [] };
const seen = () => [$("cardPrompt").textContent, $("cardProgressBadge").textContent, !$("cardAnswerBox").hidden, !ratings[0].disabled];
"""
CARD_FUNCTIONS = ["isHeldLocally", "liveElsewhere", "canRateCards", "deckOf", "shownCardKey", "renderAcademy"]


def handler(start):
    """The body of the listener the page adds at ``start``, without its braces."""
    at = PAGE.index(start)
    return re.search(r'"click", \(\) => \{\n(.*?)^ {%d}\}\);' % (len(PAGE[:at].rsplit("\n", 1)[1]) + (2 if "forEach" in start else 0)),
                     PAGE[at:], re.S | re.M).group(1)


def test_an_answer_shown_stays_until_the_next_card():
    reveal = handler('$("revealAnswerBtn").addEventListener')
    rate = handler('document.querySelectorAll("[data-rating]").forEach(btn')
    out = run(CARD_FUNCTIONS, """
      state.lease = lease(); renderAcademy();
      const steps = [seen()];
      reveal(); steps.push(seen());
      renderAcademy(); state.lease = lease({ state: "paused", revision: 2 }); renderAcademy(); steps.push(seen());
      rate(ratings[0]); steps.push(seen());
      task = deck(["c2", "c3"]); renderAcademy(); steps.push(seen());      // the rating is delivered: the deck comes back shorter
      state.lease = lease({ state: "completed" }); renderAcademy(); steps.push(seen());
      rate(ratings[0]);
      console.log(JSON.stringify([steps, state.session.cardResults.map(r => r.card_id)]));
    """, CARDS + f"const reveal = () => {{{reveal}}}; const rate = btn => {{{rate}}};")
    assert out == [[
        ["c1", "Carte 1 / 3", False, True],
        ["c1", "Carte 1 / 3", True, True],
        ["c1", "Carte 1 / 3", True, True],
        ["c2", "Carte 2 / 3", False, True],
        ["c2", "Carte 2 / 3", False, True],
        ["c2", "Carte 2 / 3", False, False]], ["c1"]]


def test_the_hint_says_what_to_do_when_a_card_cannot_be_rated():
    assert run(CARD_FUNCTIONS, """
      const hint = l => { state.lease = l; renderAcademy(); return $("cardHint").textContent; };
      console.log(JSON.stringify([hint(null), hint(lease({ holder_device_id: "phone" }))]));
    """, CARDS) == ["Démarre une session pour noter cette carte.", "Reprends la session ici pour noter cette carte."]


def test_the_question_before_deleting_a_reward_goes_after_five_seconds():
    assert run(["removeReward"], """
      let later;
      setTimeout = (f, ms) => { later = [f, ms]; };
      state.rewards = [{ id: "x" }];
      removeReward("x");
      const asked = state.rewardToDrop;
      later[0]();
      console.log(JSON.stringify([asked, later[1], state.rewardToDrop, state.rewards.length]));
    """, "let dropRewardTimer = null, rewardAskedAt = 0;") == ["x", 5000, None, 1]


def test_an_end_pressed_without_network_is_said_once_the_network_is_back():
    assert run(["isHeldLocally", "syncLease"], """
      state.lease = own("a", { state: "completed", ends_at_ms: null, remaining_sec_when_paused: 0 }); state.leaseLocal = true;
      syncLease();
      fail(new Error("no network"));
      await settle(); await settle();
      const waits = state.leaseLocal;
      syncLease();
      answer({ status: 200, body: { lease: own("a", { ends_at_ms: 9000, revision: 2 }) } });
      await settle(); await settle();
      console.log(JSON.stringify([waits, state.lease.state, state.pending.state, calls.map(c => c[0])]));
      process.exit(0);
    """, "let syncing = false;") == [True, "completed", "completed", ["/lease", "/lease", "/lease/update"]]


PAUSED = {"state": "paused", "ends_at_ms": None, "remaining_sec_when_paused": 1200}
ENDED = {"state": "completed", "ends_at_ms": None, "remaining_sec_when_paused": 0}


@pytest.mark.parametrize("last", [PAUSED, ENDED])
def test_the_session_left_before_the_one_ended_offline_keeps_the_state_it_was_left_in(last):
    out = run(["isHeldLocally", "newSession", "adopt", "syncLease"], """
      state.lease = own("a", LAST);                   // left offline: the server still has it running
      state.pending = LAST;
      newSession({ task_id: "t2", estimated_min: 25 }, true);
      state.isOffline = false;
      Object.assign(state.lease, { state: "completed", ends_at_ms: null, remaining_sec_when_paused: 0 });
      syncLease();
      answer({ status: 200, body: { lease: own("a", { ends_at_ms: 9000, revision: 4 }) } });
      await settle(); await settle();
      const l = state.lease;
      console.log(JSON.stringify([l.session_id, l.state, l.remaining_sec_when_paused, bodies.at(-1), state.former, armed]));
      process.exit(0);
    """.replace("LAST", json.dumps(last)), """
      let syncing = false, endNotificationTimer; const now = () => 0, uuidv7 = () => "b", SCHEMA_VERSION = "1", LEASE_TTL_MS = 1;
      const select = { value: "5" }, $ = () => select;
      state.isOffline = true; state.former = [];
      const emitSegment = () => { throw new Error("nothing to send"); };
      let armed = null;                               // the state for which the end's timer is set, if any
      const scheduleEndNotification = () => { armed = state.lease && state.lease.state === "running" ? state.lease.session_id : null; };
    """)
    assert out == ["a", last["state"], last["remaining_sec_when_paused"],
                   {"device_id": "pc", "session_id": "a", "revision": 4, **last}, [], None]


def test_the_break_is_the_ended_session_s_even_if_the_lease_changes_meanwhile():
    assert run(["isHeldLocally", "forgetEnded", "finalizeSession"], """
      state.lease = own("b", { task_id: "t" }); state.session = {};
      finalizeSession("completed");
      state.lease = null;
      sent({ actual_min: 1 });
      await settle();
      console.log(JSON.stringify([breaks, finalizing]));
    """, """
      let finalizing = false, sent, endNotificationTimer; const breaks = [];
      const remainingSec = () => 0, changeState = c => Object.assign(state.lease, c), getTask = () => null, notify = () => {};
      const emitSegment = () => new Promise(r => { sent = r; }), startBreak = id => breaks.push(id);
    """) == [["b"], False]


def test_a_session_stored_by_an_older_version_keeps_the_cards_it_has_rated():
    line = re.search(r"^ *if \(!state\.session\.ratedCards\).*$", PAGE, re.M).group(0)
    assert run([], f"""
      state.session = {{ cardIndex: 2, cardResults: [{{ card_id: "c1" }}, {{ card_id: "c2" }}] }};
      {line}
      console.log(JSON.stringify(state.session.ratedCards));
    """) == ["c1", "c2"]


def test_ratings_made_in_a_pause_leave_when_another_device_takes_over():
    script = """
      const sent = [];
      emitSegment = outcome => sent.push([outcome, state.lease.holder_device_id]);
      state.lease = own("a", { state: "paused" });
      state.session = { segmentStartedAtMs: null, cardResults: [{ card_id: "c1" }] };
      adopt(own("a", { state: "paused", holder_device_id: "phone", revision: 2 }));
      console.log(JSON.stringify([sent, state.lease.holder_device_id]));
    """
    before = "let emitSegment, endNotificationTimer; const scheduleEndNotification = () => {};"
    assert run(["isHeldLocally", "adopt"], script, before) == [[["paused", "pc"]], "phone"]


ENERGY = """
  const select = { value: "3" }, $ = () => select, sent = [], ENERGY_SETTLE_MS = 0, SCHEMA_VERSION = "1.1.0";
  let n = 0, energyTimer; const uuidv7 = () => `e${++n}`, now = () => 60001, renderOutbox = () => {}, awardPoints = () => { points++; };
  let points = 0; const flushOutbox = () => {};
  Object.assign(state, { outbox: [], unsentEventIds: new Set(), awardedEventIds: [], history: [],
    session: { segmentStartedAtMs: 1, cardResults: [] } });
  const choose = v => { select.value = v; recordEnergy(); };
  const queue = () => state.outbox.map(e => [e.event_id, e.outcome, e.actual_min, e.post_energy]);
"""


def test_the_energy_chosen_after_the_end_is_kept_whether_the_end_has_left_or_not():
    assert run(["emitSegment", "recordEnergy"], """
      state.lease = own("s", { task_id: "t" });
      choose("2");                                       // during the session: it leaves with the end
      const during = queue();
      state.session.ended = { session_id: "s", task_id: "t" };
      emitSegment("completed");
      choose("4");                                       // the end has not left yet: it says it
      const waiting = queue();
      state.unsentEventIds.delete("e1");                 // sent, answered or not
      choose("5"); choose("1");
      const after = queue();
      state.unsentEventIds.clear(); state.lease = own("other", { task_id: "u" }); choose("2");   // another lease was adopted
      const whose = state.outbox.map(e => e.session_id + e.task_id);
      state.session.cardResults = [{ card_id: "c" }]; emitSegment("paused");      // the other one's own segment
      console.log(JSON.stringify([during, waiting, after, whose, points, queue().pop()[3]]));
      process.exit(0);
    """, ENERGY) == [[], [["e1", "completed", 1, 4]], [["e1", "completed", 1, 4], ["e2", "paused", 0, 1]], ["st", "st", "st"], 2, 3]


def test_an_event_being_sent_no_longer_changes():
    assert run(["flushOutbox"], """
      state.outbox = [{ event_id: "e1" }]; state.unsentEventIds = new Set(["e1"]);
      flushOutbox();
      console.log(JSON.stringify([...state.unsentEventIds]));
      process.exit(0);
    """, "let retryTimer; const callApi = () => new Promise(() => {});") == []


def test_a_new_session_forgets_the_energy_of_the_one_before():
    assert run(["isHeldLocally", "newSession"], """
      state.lease = own("a", { state: "completed" });
      newSession({ task_id: "t", estimated_min: 25 }, true);
      console.log(JSON.stringify(select.value));
    """, """
      const select = { value: "5" }, $ = () => select, now = () => 0, uuidv7 = () => "b", SCHEMA_VERSION = "1", LEASE_TTL_MS = 1;
      const scheduleEndNotification = () => {}, syncLease = () => {};
    """) == "3"


def test_a_session_ended_resumed_or_taken_over_here_does_not_inherit_the_energy_of_the_one_before():
    before = """
      const select = { value: "5" }, $ = () => select, now = () => 0, remainingSec = () => 60, activeTask = () => null;
      const liveElsewhere = () => false, scheduleEndNotification = () => {}, getTask = () => null, startBreak = () => {};
      const changeState = c => Object.assign(state.lease, c), window = {};
      let finalizing = false, endNotificationTimer, left; const emitSegment = async () => { left = select.value; return null; };
      const old = holder => { select.value = "5"; state.lease = own("a", { task_id: "t", state: "paused", holder_device_id: holder });
        state.session = { segmentStartedAtMs: null, ratedCards: [], cardResults: [], ended: { session_id: "b" } }; };
    """
    assert run(["isHeldLocally", "forgetEnded", "finalizeSession", "startSession", "takeOver"], """
      old("pc"); startSession(); const resumed = [select.value, state.session.ended];
      old("pc"); await finalizeSession("completed"); const ended = [left, state.session.ended.session_id];
      old("phone"); const taken = takeOver(); answer({ status: 200, body: { lease: own("a", { state: "paused" }) } }); await taken;
      console.log(JSON.stringify([resumed, ended, [select.value, state.session.ended ?? null]]));
    """, before) == [["3", None], ["3", "a"], ["3", None]]


def test_an_address_opens_its_task_and_starts_it_unless_a_session_is_open():
    out = run(["isHeldLocally", "liveElsewhere", "getTask", "openAskedTask"], """
      const visit = (query, lease) => {
        state.lease = lease; did.length = 0; location.href = "http://127.0.0.1:8765/" + query;
        openAskedTask(new URL(location.href).searchParams);
        return [...did, at];
      };
      const phone = expires_at_ms => own("s", { holder_device_id: "phone", expires_at_ms });
      console.log(JSON.stringify([
        visit("?tache=t1&demarrer=1", null), visit("?tache=t1", null), visit("?tache=gone&demarrer=1", null),
        visit("?tache=t1&demarrer=1", own("s", { state: "paused" })),
        visit("?tache=t1&demarrer=1", own("s", { state: "completed" })),
        visit("?tache=t1&demarrer=1", phone(2000)), visit("?tache=t1&demarrer=1", phone(500)),
        visit("?tache=t1&device=b", null)]));
    """, """
      state.tasks = [{ task_id: "t1" }];
      const did = [], location = { href: "" }, now = () => 1000;
      let at = "";
      const history = { replaceState: (a, b, url) => { at = url.search; } };
      const selectTask = id => did.push(id), startSession = () => did.push("start");
    """)
    started = ["t1", "start", ""]
    assert out == [started, ["t1", ""], [""], [""], started, [""], started, ["t1", "?device=b"]]
