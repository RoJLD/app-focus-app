# App Focus

A focus timer whose tasks come from connectors: a local server and the web app it serves, with one session shared between the PC and the phone. An installable web app, in French.

For anyone who finds it hard to get started.

## Run it

Python 3.10 or later.

```bash
pip install -e .
focus-connector --help
pip install pytest && pytest     # the tests
```

## Your data

The app keeps its state in `~/.focus-connector` (or `$FOCUS_CONNECTOR_HOME`), outside this repository. The files in `fixtures/` are invented.

The code's comments cite an internal specification (`SPEC §…`, `ADR`, `wi-…`) that is not part of this repository.

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): you may use, change and share this code for any noncommercial purpose.

To use it in a paid product or service, or to sell it, ask for a commercial license first: open an issue in this
repository.

The third-party libraries it installs keep their own licenses.
