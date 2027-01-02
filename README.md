# App Focus

A focus timer whose tasks come from connectors: a local server and the web app it serves, with one session shared between the PC and the phone. An installable web app, in French.

For anyone who finds it hard to get started.

## Run it

Python 3.10 or later.

```bash
pip install -e .
focus-connector serve --root <folder of the brain>     # http://127.0.0.1:8765, stopped by focus-connector stop
focus-connector --help
pip install pytest && pytest     # the tests
```

On Windows, `install.ps1` prints what is left to install, and `install.ps1 -Apply` does it. Run it again in a new clone:
the command then loads that clone, once the server is stopped and started again.

## Opened by another app

On the PC, `http://127.0.0.1:8765/?tache=<task_id>` opens the page on that task (`GET /api/tasks` gives the ids), and
`&demarrer=1` also starts its session. A session already open, here or on another device, is left as it is.

## Your data

The app keeps its state in `~/.focus-connector` (or `$FOCUS_CONNECTOR_HOME`), outside this repository. The files in `fixtures/` are invented.

Three theatre apps on the hub's bus can show their next session here: the troupe's, the actor's notebook, which also adds the
lines still to learn as tasks, and the director's. Name those you have in `theatre.json`, in that same folder, then restart the
connector; without the file, nothing changes:

```json
{"v": 1, "troupe": "my-troupe-app", "notebook": "my-notebook-app", "director": "my-director-app"}
```

## Revision cards

A deck is one task a day: the cards due, then a few new ones. Its cards come from a workbook, or from the courses of
[Academy](https://github.com/RoJLD/academy), read in a clone of that repository:

```bash
focus-connector deck add interviews --course ../academy/content/probabilites --course ../academy/content/statistiques --new-per-day 5
focus-connector deck check
```

The courses are only read. A card added to a course joins the deck as a new card; the others keep their schedule.

## What comes from the app kit

The page's day and night and its palette are [app-kit](https://github.com/RoJLD/app-kit)'s: `web/ui/look.js` is its file, and
`web/look.css` holds Focus's colours under its names. `tests/test_personal.py` looks for the same personal things as the kit's
own check: keys, mail addresses, home folders. Most of the rest of the kit serves Node apps: Focus has its own server and store, in
Python.

## The screens, as files

`screens/` describes each screen: whom it is for, its question, its buttons, what each one saves and its states. The
page does not read these files; `tests/test_screens.py` fails when a button or a field of the
page's HTML has no sheet.

The code's comments cite an internal specification (`SPEC §…`, `ADR`, `wi-…`) that is not part of this repository.

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): you may use, change and share this code for any noncommercial purpose.

To use it in a paid product or service, or to sell it, ask for a commercial license first: open an issue in this
repository.

The third-party libraries it installs keep their own licenses.
