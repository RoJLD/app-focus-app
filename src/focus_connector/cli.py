# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""``focus-connector``: the Brain connector of the focus app on the PC.

    focus-connector serve [--port 8765] [--brain CMD] [--root DIR] [--state DIR] [--refresh S] [--origin URL --via HOST]
    focus-connector stop [--port 8765]
    focus-connector pair [--state DIR]
    focus-connector devices [revoke ID] [--json] [--state DIR]
    focus-connector check [--brain CMD] [--root DIR]
    focus-connector tasks [--brain CMD] [--root DIR] [--json]
    focus-connector deck add ID (--xlsx FILE [--sheet S] | --course DIR [--course DIR ...]) [--title T]
                                [--deadline YYYY-MM-DD] [--new-per-day N] [--session-cards N] [--state DIR]
    focus-connector deck set ID [--title T] [--deadline D] [--new-per-day N] [--session-cards N] [--state DIR]
    focus-connector deck check [ID] [--json] [--state DIR]
    focus-connector deck due [ID] [--json] [--state DIR]

Exit codes: 0 fine; 1 the engine failed or answered in a format this connector does not read, or a deck or its
source is not readable (``deck``), or a deck exists already (``deck add``); 3 the installed engine is too old (no
``brain focus record`` or no queue contract ``v``: brain >= 0.8.0 needed).

``serve`` announces each outcome it records on the hub's bus (``hub/focus/session_fin``) when its environment gives
``HUB_BUS_URL`` (``mqtt://127.0.0.1:1883``) and the identity ``focus``'s password (or ``HUB_BUS_USER``'s) is found:
the brain's secrets store ``hub-bus-focus``, else ``HUB_BUS_PASSWORD_FOCUS``, else ``HUB_BUS_PASSWORD``;
without them the bus is off and says why at start and in ``/api/health``. On the same bus it reads Plantes'
``hub/plantes/pause``, the round proposed for the break after a completed session, which the PWA shows on its break
screen (« Tournée : N plantes (~M min) »); ``PLANTES_URL``, when set, is the Plantes page its link opens. It also
reads the theatre apps' topics (:mod:`.theatre`, once ``<state>/theatre.json`` names them) and Envies' retained reward pool
(``hub/envies/etat/recompenses``): the end screen of a completed session offers three of its entries and publishes the owner's pick as ``hub/focus/recompense_choisie``; nothing is offered without the bus or
with an empty pool.

``serve`` also keeps the session lease (``/api/lease``, ``<state>/lease.json``): a lease file it cannot read, or of a
newer version, stops it with exit 1 and is left as it is.

The phone: in the network profile (``<state>/profile.json``, written by ``install.ps1 -Profile network -Origin URL``,
or ``serve --origin URL --via HOST``) ``serve`` also answers the entry proxy's requests, from devices paired with a
one-time code: ``pair`` prints one (10 minutes, one use), ``devices`` lists the devices paired, ``devices revoke ID``
forgets one.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path

from . import __version__, academy, access, connector, engine, lease, mapping
from .bus import Bus

EXIT_FAIL, EXIT_TOO_OLD = 1, 3


def _state_dir(given: str) -> Path:
    if given:
        return Path(given)
    if os.environ.get("FOCUS_CONNECTOR_HOME"):
        return Path(os.environ["FOCUS_CONNECTOR_HOME"])
    return Path.home() / ".focus-connector"


def _brain(given: str) -> list[str]:
    text = given or os.environ.get("FOCUS_CONNECTOR_BRAIN") or "brain"
    if os.name != "nt":
        return shlex.split(text)
    # Windows: backslashes are path separators, not escapes; a quoted word loses its quotes.
    return [w[1:-1] if len(w) > 1 and w[0] == w[-1] == '"' else w for w in shlex.split(text, posix=False)]


def cmd_check(args) -> int:
    brain = _brain(args.brain)
    print(f"engine: {engine.version(brain)}")
    code = 0
    try:
        docs = engine.queue(brain, args.root)
        print(f"queue: v {engine.QUEUE_V}, {len(docs)} project(s), {sum(len(d['entries']) for d in docs)} entries")
    except engine.SchemaMismatch as exc:
        print(f"queue: {exc}", file=sys.stderr)
        code = EXIT_TOO_OLD if isinstance(exc, engine.EngineTooOld) else EXIT_FAIL
    except engine.EngineError as exc:
        print(f"queue: {exc}", file=sys.stderr)
        code = EXIT_FAIL
    if engine.has_focus_record(brain):
        print("focus record: available")
    else:
        print(f"focus record: missing: the installed engine has no `brain focus record` (brain >= {engine.NEEDS} "
              "needed); outcomes would wait in the app's outbox", file=sys.stderr)
        code = EXIT_TOO_OLD
    return code


def cmd_tasks(args) -> int:
    try:
        docs = engine.queue(_brain(args.brain), args.root)
    except engine.SchemaMismatch as exc:
        print(f"focus-connector: {exc}", file=sys.stderr)
        return EXIT_TOO_OLD if isinstance(exc, engine.EngineTooOld) else EXIT_FAIL
    except engine.EngineError as exc:
        print(f"focus-connector: {exc}", file=sys.stderr)
        return EXIT_FAIL
    import time
    tasks = mapping.tasks(docs, int(time.time() * 1000), f"http://127.0.0.1:{args.port}")
    if args.json:
        print(json.dumps(tasks, ensure_ascii=False, indent=1))
    else:
        for t in tasks:
            sig = t["priority_signals"]
            due = f"  due {sig['deadline_iso']}" if sig["deadline_iso"] else ""
            print(f"{sig['source_priority']:>3}  {t['external_ref']}  {t['title']}{due}")
    return 0


def cmd_serve(args) -> int:
    from .server import serve
    brain = _brain(args.brain)
    state = _state_dir(args.state)
    try:
        profile = access.load_profile(state, args.origin, args.via)
        conn = connector.Connector(brain, state, root=args.root,
                                   fallback_base=f"http://127.0.0.1:{args.port}", refresh_s=args.refresh,
                                   bus=Bus.from_env(), plantes_url=os.environ.get("PLANTES_URL", ""))
    except (connector.StateTooNew, lease.LeaseStateError, access.ProfileError) as exc:
        print(f"focus-connector: {exc}", file=sys.stderr)
        return EXIT_FAIL
    if not engine.has_focus_record(brain):
        print(f"focus-connector: warning: the installed engine ({engine.version(brain)}) has no `brain focus record` "
              f"(brain >= {engine.NEEDS} needed): outcomes will wait in the app's outbox", file=sys.stderr)
    devices = access.DeviceStore(state, conn.now_ms)
    if devices.error:
        print(f"focus-connector: warning: {devices.error}", file=sys.stderr)
    try:
        httpd = serve(conn, args.port, profile, devices)
    except OSError as exc:
        print(f"focus-connector: port {args.port}: {exc.strerror or exc}", file=sys.stderr)
        return EXIT_FAIL
    conn.start()
    bus = conn.bus.status()
    print(f"Focus app on http://127.0.0.1:{httpd.server_address[1]}/ (Ctrl+C to stop); profile: {profile.describe()}; "
          f"hub bus: {'on (' + bus['url'] + ' as ' + bus['user'] + ', reading ' + ', '.join(r['topic'] for r in bus['reads']) + ')' if bus['enabled'] else 'off (' + bus['why'] + ')'}",
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        conn.stop()
        httpd.server_close()
    return 0


def cmd_stop(args) -> int:
    """Ask the connector serving on 127.0.0.1:``port`` to stop; 0 too when none answers (already stopped)."""
    import http.client
    try:
        c = http.client.HTTPConnection("127.0.0.1", args.port, timeout=5)
        c.request("POST", "/api/shutdown", body=b"{}", headers={"Content-Type": "application/json"})
        status = c.getresponse().status
        c.close()
    except OSError:
        print(f"no connector answers on port {args.port}: nothing to stop")
        return 0
    if status != 200:
        print(f"focus-connector: port {args.port} answered {status}: not this connector?", file=sys.stderr)
        return EXIT_FAIL
    print(f"the connector on port {args.port} stops")
    return 0


def _devices(args) -> access.DeviceStore:
    import time
    return access.DeviceStore(_state_dir(args.state), lambda: int(time.time() * 1000))


def cmd_pair(args) -> int:
    store = _devices(args)
    try:
        made = store.new_code()
    except access.AccessError as exc:
        print(f"focus-connector: {exc}", file=sys.stderr)
        return EXIT_FAIL
    import datetime as dt
    until = dt.datetime.fromtimestamp(made["expires_at_ms"] / 1000).strftime("%H:%M")
    try:
        profile = access.load_profile(_state_dir(args.state))
    except access.ProfileError:
        profile = access.Profile()
    where = profile.origin if profile.network else "the app's address (the network profile is not set up: install.ps1)"
    print(f"pairing code: {made['code']} (until {until}, one use); open {where} on the device and type it")
    return 0


def cmd_devices(args) -> int:
    store = _devices(args)
    if store.error:
        print(f"focus-connector: {store.error}", file=sys.stderr)
        return EXIT_FAIL
    if args.action == "revoke":
        if not args.device_id:
            print("focus-connector: devices revoke ID", file=sys.stderr)
            return EXIT_FAIL
        if not store.revoke(args.device_id):
            print(f"focus-connector: no device {args.device_id}", file=sys.stderr)
            return EXIT_FAIL
        print(f"device {args.device_id} revoked: its next call is refused, it must pair again")
        return 0
    found = store.list()
    if args.json:
        print(json.dumps(found, ensure_ascii=False, indent=1))
        return 0
    import datetime as dt

    def day(ms):
        return dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M") if ms else "-"
    for d in found:
        print(f"{d['device_id']}  {d['name']}  paired {day(d['paired_at_ms'])}  last seen {day(d['last_seen_ms'])}")
    if not found:
        print("no device paired (focus-connector pair)")
    return 0


def _deck_path(args) -> Path:
    return _state_dir(args.state) / academy.FOLDER / f"{args.deck_id}.json"


def _deck_settings(args, data: dict) -> str | None:
    """Apply --title, --deadline, --new-per-day, --session-cards to ``data``; an error message, or None."""
    if args.deadline is not None:
        if args.deadline and academy.parse_date(args.deadline) is None:
            return f"--deadline {args.deadline!r}: a date YYYY-MM-DD (or '' for none)"
        data["deadline_iso"] = args.deadline or None
    for key, value, low in (("new_per_day", args.new_per_day, 0), ("session_cards", args.session_cards, 1)):
        if value is not None:
            if value < low:
                return f"--{key.replace('_', '-')} must be {low} or more"
            data[key] = value
    if args.title:
        data["title"] = args.title
    return None


def cmd_deck_add(args) -> int:
    if not academy.DECK_ID.match(args.deck_id):
        print(f"focus-connector: deck id {args.deck_id!r}: lowercase letters, digits and '-', 40 at most",
              file=sys.stderr)
        return EXIT_FAIL
    path = _deck_path(args)
    if path.exists() or academy.backup_path(path).exists():
        print(f"focus-connector: {path} (or its .bak) exists: a deck is never replaced; `deck set` changes its "
              "settings", file=sys.stderr)
        return EXIT_FAIL
    if args.course and args.sheet:
        print("focus-connector: --sheet goes with --xlsx", file=sys.stderr)
        return EXIT_FAIL
    if args.course:
        # the same folder given twice would give each of its cards twice
        data = academy.new_deck(args.deck_id, courses_at=list(dict.fromkeys(str(Path(c).resolve()) for c in args.course)))
    else:
        data = academy.new_deck(args.deck_id, str(Path(args.xlsx).resolve()), sheet=args.sheet)
    try:
        read = academy.read_source(data["source"])
    except academy.SourceError as exc:
        print(f"focus-connector: {exc}", file=sys.stderr)
        return EXIT_FAIL
    if args.xlsx:
        data["source"]["sheet"] = read.sheet
    error = _deck_settings(args, data)
    if error:
        print(f"focus-connector: {error}", file=sys.stderr)
        return EXIT_FAIL
    academy.save_deck(path, data)
    skipped = ", ".join(f"{n} {why}" for why, n in read.skipped.items()) or "none"
    origin = f"{len(data['source']['paths'])} course(s)" if args.course else f"sheet {read.sheet!r}"
    print(f"deck {args.deck_id}: {len(read.cards)} card(s) from {origin} (skipped: {skipped}); {path}")
    return 0


def cmd_deck_set(args) -> int:
    path = _deck_path(args)
    try:
        data = academy.load_deck(path)
    except FileNotFoundError:
        print(f"focus-connector: no deck {args.deck_id} ({path})", file=sys.stderr)
        return EXIT_FAIL
    except academy.DeckError as exc:
        print(f"focus-connector: {exc}; left as it is (its previous version: {academy.backup_path(path)})",
              file=sys.stderr)
        return EXIT_FAIL
    error = _deck_settings(args, data)
    if error:
        print(f"focus-connector: {error}", file=sys.stderr)
        return EXIT_FAIL
    academy.save_deck(path, data)
    print(f"deck {args.deck_id}: deadline {data.get('deadline_iso') or 'none'}, {data.get('new_per_day')} new a day, "
          f"{data.get('session_cards')} card(s) a session")
    return 0


def _library(args) -> academy.Library:
    import time
    return academy.Library(_state_dir(args.state) / academy.FOLDER, lambda: int(time.time() * 1000))


def _print_summary(s: dict) -> None:
    if s.get("error"):
        print(f"deck {s['deck_id']}: unreadable, left as it is: {s['error']}")
        return
    skipped = ", ".join(f"{n} {why}" for why, n in s["skipped"].items()) or "none"
    boxes = " ".join(f"{b}:{n}" for b, n in s["boxes"].items())
    print(f"deck {s['deck_id']} ({s['title']}): {s['cards']} card(s), skipped {skipped}; boxes {boxes}, "
          f"{s['new']} new; due today {s['due_today']} (a session shows {s['session']}); deadline "
          f"{s['deadline_iso'] or 'none'}; {s['applied_events']} outcome(s) applied")
    if s.get("source_error"):
        print(f"  source: {s['source_error']}")


def cmd_deck_check(args) -> int:
    summaries = [s for s in _library(args).summaries() if not args.deck_id or s["deck_id"] == args.deck_id]
    if args.deck_id and not summaries:
        print(f"focus-connector: no deck {args.deck_id}", file=sys.stderr)
        return EXIT_FAIL
    if args.json:
        print(json.dumps(summaries, ensure_ascii=False, indent=1))
    else:
        for s in summaries:
            _print_summary(s)
        if not summaries:
            print("no deck (focus-connector deck add)")
    broken = any(s.get("error") or s.get("source_error") or s.get("cards") is None for s in summaries)
    return EXIT_FAIL if broken else 0


def cmd_deck_due(args) -> int:
    lib = _library(args)
    tasks, warnings = lib.tasks(f"http://127.0.0.1:{args.port}")
    for w in warnings:
        print(f"focus-connector: {w['message']}", file=sys.stderr)
    tasks = [t for t in tasks if not args.deck_id or t["academy_deck"]["deck_id"] == args.deck_id]
    if args.json:
        print(json.dumps(tasks, ensure_ascii=False, indent=1))
        return 0
    for t in tasks:
        sig = t["priority_signals"]
        print(f"{sig['source_priority']:>3}  {t['external_ref']}  {t['title']}  ~{t['estimated_min']} min")
        for c in t["academy_deck"]["cards"]:
            print(f"     {c['card_id']:<8} {c['ease_bucket']:<6} {c['prompt'].splitlines()[0][:90]}")
    if not tasks:
        print("nothing due today")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="focus-connector", description="The Brain connector of the focus app, on this PC.")
    p.add_argument("--version", action="version", version=f"focus-connector {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--brain", default="", help="the engine's command (default: $FOCUS_CONNECTOR_BRAIN, else brain)")
        sp.add_argument("--root", default=os.environ.get("FOCUS_CONNECTOR_ROOT", ""),
                        help="the brain checkout whose registry lists the projects (brain --root; default: "
                             "$FOCUS_CONNECTOR_ROOT, else the engine's own resolution from the current folder)")

    s = sub.add_parser("serve", help="serve the PWA, fetchTasks, applyOutcome and the session lease on 127.0.0.1",
                       epilog="hub bus: HUB_BUS_URL in the environment and the identity's password (the brain's "
                              "secrets store hub-bus-focus, else HUB_BUS_PASSWORD_FOCUS, else HUB_BUS_PASSWORD; "
                              "HUB_BUS_USER, default focus) announce each recorded outcome as hub/focus/session_fin and read "
                              "Plantes' round for the break (hub/plantes/pause) and Envies' reward pool "
                              "(hub/envies/etat/recompenses: three entries offered after a completed session, the "
                              "pick published as hub/focus/recompense_choisie); PLANTES_URL: the Plantes page the "
                              "break screen links to")
    common(s)
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--state", default="", help="the state folder (default: $FOCUS_CONNECTOR_HOME, else ~/.focus-connector)")
    s.add_argument("--refresh", type=float, default=connector.REFRESH_S,
                   help="seconds between two snapshots of the queue (default 300)")
    s.add_argument("--origin", default="", help="the network profile's https address the phone opens (default: "
                                                "<state>/profile.json's, written by install.ps1)")
    s.add_argument("--via", default="", help="the Host the entry proxy sends: Tailscale serve's name:port (default: "
                                             "the profile's)")
    s.set_defaults(func=cmd_serve)
    st = sub.add_parser("stop", help="stop the connector serving on this PC (brain down focus)")
    st.add_argument("--port", type=int, default=8765)
    st.set_defaults(func=cmd_stop)
    pa = sub.add_parser("pair", help="a one-time code (10 minutes) that pairs a device reaching the app through the "
                                     "network profile")
    pa.add_argument("--state", default="", help="the state folder (default: $FOCUS_CONNECTOR_HOME, else "
                                                "~/.focus-connector)")
    pa.set_defaults(func=cmd_pair)
    dv = sub.add_parser("devices", help="the devices paired; devices revoke ID forgets one")
    dv.add_argument("action", nargs="?", choices=["list", "revoke"], default="list")
    dv.add_argument("device_id", nargs="?", default="")
    dv.add_argument("--json", action="store_true")
    dv.add_argument("--state", default="", help="the state folder (default: $FOCUS_CONNECTOR_HOME, else "
                                                "~/.focus-connector)")
    dv.set_defaults(func=cmd_devices)
    c = sub.add_parser("check", help="the engine's version, its queue contract and brain focus record")
    common(c)
    c.set_defaults(func=cmd_check)
    t = sub.add_parser("tasks", help="the tasks the connector would serve now (one export of the queue)")
    common(t)
    t.add_argument("--port", type=int, default=8765, help="the port the tasks' fallback_url names")
    t.add_argument("--json", action="store_true", help="the CanonicalFocusTask list as JSON")
    t.set_defaults(func=cmd_tasks)

    d = sub.add_parser("deck", help="the Academy's decks: revision cards read from a workbook or from courses, scheduled here")
    dsub = d.add_subparsers(dest="deck_cmd", required=True)

    def state(sp):
        sp.add_argument("--state", default="", help="the state folder (default: $FOCUS_CONNECTOR_HOME, else "
                                                     "~/.focus-connector); the decks are in its academy/")

    def settings(sp):
        sp.add_argument("--title", default="", help="the deck's name in the app")
        sp.add_argument("--deadline", default=None, help="the exam's date, YYYY-MM-DD ('' removes it): no review "
                                                         "is set after the day before, and the deck's rank rises")
        sp.add_argument("--new-per-day", type=int, default=None, help=f"new cards a day (default {academy.NEW_PER_DAY})")
        sp.add_argument("--session-cards", type=int, default=None,
                        help=f"cards shown in one session at most (default {academy.SESSION_CARDS})")

    da = dsub.add_parser("add", help="a new deck on a workbook of multiple-choice questions, or on Academy courses (read only)")
    da.add_argument("deck_id")
    origin = da.add_mutually_exclusive_group(required=True)
    origin.add_argument("--xlsx", help="the workbook: one question a row, id in A, question in B, "
                                       "choices in C-E, the right one filled light green")
    origin.add_argument("--course", action="append", metavar="DIR",
                        help="a course's folder in the Academy's content/ (its flashcards); repeat it for a deck on "
                             "several courses")
    da.add_argument("--sheet", default=None, help="the sheet (default: the first)")
    state(da)
    settings(da)
    da.set_defaults(func=cmd_deck_add)
    ds = dsub.add_parser("set", help="change a deck's settings (its schedule is kept)")
    ds.add_argument("deck_id")
    state(ds)
    settings(ds)
    ds.set_defaults(func=cmd_deck_set)
    dc = dsub.add_parser("check", help="each deck: its cards, the rows skipped, its boxes, what is due today")
    dc.add_argument("deck_id", nargs="?", default="")
    state(dc)
    dc.add_argument("--json", action="store_true")
    dc.set_defaults(func=cmd_deck_check)
    dd = dsub.add_parser("due", help="the task each deck would serve now, and its cards")
    dd.add_argument("deck_id", nargs="?", default="")
    state(dd)
    dd.add_argument("--port", type=int, default=8765, help="the port the tasks' fallback_url names")
    dd.add_argument("--json", action="store_true", help="the CanonicalFocusTask list as JSON")
    dd.set_defaults(func=cmd_deck_due)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # the queue's titles are UTF-8, whatever the console's code page
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parser().parse_args(argv)
    return args.func(args)
