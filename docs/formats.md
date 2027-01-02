# Formats and versions

Every file this project writes and reads back (a configuration, a state file, a cache, an export, a message) is a
format, listed below with its version. The rule is tolerant readers, strict writers:

- a reader keeps what it does not know (a note, the file kept as written) and reads an older version as it was
  written;
- a writer writes only what it knows, and a version field (`v`) says which;
- a file of a higher version than the reader knows is refused, never overwritten;
- a format that moves (a field removed, a type narrowed, a new required field) is a minor version, with its migration
  and the fixtures of its older version, `fixtures/formats/<format>/v<N>/older.*`, which the tests read
  (`tests/conftest.py`, `old_formats`); an optional field added is a patch.

The connector's formats below come with `wi-app-focus-brain-connector` (`src/focus_connector/`).

| Format | Where | Version | Unknown field or key (read mode) | Higher `v` |
|---|---|---|---|---|
| The three messages (`CanonicalFocusTask`, `SessionOutcomeEvent`, `ActiveSessionLease`) | exchanged between the PWA and the connector (`/api/tasks`, `/api/outcomes`, `/api/lease*`, the lease's event stream) | `schema_version` 1.1.0 (`src/focus_connector/canonical_focus_task.schema.json`, the dossier's ADR-001; SemVer: an optional field is a minor, a breaking change of a required one 2.0.0) | allowed and ignored (the schema declares no `additionalProperties`); the connector adds `brain_entry` to its tasks. A `paused` outcome without time nor card carries the energy chosen once the session is over: recorded, not announced on the bus | a `schema_version` other than 1.1.0 is refused (0x01) |
| The connector's snapshot | `<state>/snapshot.json` (`~/.focus-connector` by default) | `v` 1 (`connector.SNAPSHOT_V`): `updated_at_ms`, `tasks`, `refs` (`task_id` -> `external_ref` of every task served) | a cache: an unreadable or older file is rebuilt by the next refresh | refused: the connector does not start, the file is kept |
| The queue it reads | `brain queue --all --json` (the engine's) | `v` 1 (the engine's `schemas/queue.schema.json`); `fixtures/queue/all.json` | ignored | refused (0x01), the last snapshot kept |
| An Academy deck (`wi-app-focus-academy-deck`) | `<state>/academy/<deck_id>.json`, the previous one as `.json.bak` | `v` 1 (`academy.DECK_V`): `deck_id`, `title`, `source` (`kind` xlsx-mcq, `path`, `sheet`; or `kind` academy-course, `paths`, which an older connector refuses without touching the deck), `deadline_iso`, `new_per_day`, `session_cards`, `cards` (card id -> `box`, `due`, `seen`, `reviews`, `lapses`, `last`, `hash`), `applied` (`event_id` -> time); `fixtures/formats/academy-deck/v1/` | kept as written, at every level | refused: no task, outcomes wait (0x03), never rewritten |
| The workbook a deck reads | the owner's `.xlsx`, read only | the layout of `xlsx.Layout` (id A, question B, choices C-E, the right one filled `FFD6E3BC`) | other columns and sheets ignored | — |
| The courses a deck reads | folders of the Academy's `content/`, read only | `course.json` (`id`, `lessons`: `id`, `order`, `status`) and `quiz/<lesson>.json` (`flashcards`: `front`, `back`), course formats 1 and 2 | ignored | — |
| The bus message `hub/focus/session_fin` | published on the hub's MQTT broker, read by Radar and the hub's journal | the envelope's `version` 1 (the hub's bus catalogue): `type` session_fin, `source` focus, `ts`, `data` **sessionId**, **minutes**, **outcome**, eventId, startedAt, endedAt | a reader ignores it (the contract's rule) | a change of meaning raises `version`; the connector then sends both during the move |
| The focus ledger line it writes | `brain focus record` (the engine's `$BRAIN_HOME/ledger/focus/<yyyy-mm>.jsonl`) | `v` 1 (the engine's `schemas/focus.schema.json`); the connector adds `minutes_claimed` when the lease counted less than the device claimed (`wi-app-focus-lease-server`) | the engine keeps them | the engine's to refuse |
| The deploy profile (`wi-app-focus-lease-server`) | `<state>/profile.json`, written by `install.ps1` | `v` 1 (`access.PROFILE_V`): `profile` local or network, `origin` (https), `via` (the tailnet name:port the entry proxy sends as `Host`), `entry`, `port`; no file: local | ignored | refused: `serve` does not start (exit 1) |
| The theatre apps (`theatre.load_apps`) | `<state>/theatre.json`, written by hand | `v` 1 (`theatre.APPS_V`): `troupe`, `notebook`, `director` (optional, added 2027-01-02), the apps' identities on the hub's bus, any may be left out; no file: nothing is read | ignored | set aside, never rewritten: no app is read and `/api/health` `theatre.error` says why; the connector starts |
| The paired devices (`wi-app-focus-lease-server`) | `<state>/devices.json` | `v` 1 (`access.DEVICES_V`): `devices` (device id -> `name`, `token_sha256`, `paired_at_ms`, `last_seen_ms`), `codes` (`sha256`, `expires_at_ms`), `wrong`, `tries`; never a token or a code in clear | kept as written | refused, never overwritten: no device is paired (a remote call answers 401), `serve` and `devices` say why |
| The session lease (`wi-app-focus-lease-server`) | `<state>/lease.json` | `v` 1 (`lease.LEASE_V`): `revision` (the counter, never back), `lease` (the `ActiveSessionLease` or null), `grants` (`session_id`, `task_id`, `device_id`, `from_ms`, `to_ms` null while held), `counted` (`event_id` -> `at_ms`, `minutes`, `claimed`, `trimmed_ms`, `spans`); the last 30 days; `fixtures/formats/session-lease/v1/` | kept as written (top-level keys) | refused: the connector does not start, the file is kept; an unreadable file too (a revision must not go back) |
