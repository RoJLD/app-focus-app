"""A stand-in for the Brain's engine in the tests: the two commands the connector runs, driven by the environment.

- ``FAKE_QUEUE``: the file ``queue --all --json`` prints; ``FAKE_SLEEP``: seconds it takes first; ``FAKE_QUEUE_EXIT``:
  its exit code.
- ``FAKE_LEDGER``: the JSONL file ``focus record`` appends to, once per event_id (the engine's behaviour);
  ``FAKE_OLD=1``: an engine before 0.8.0, which has no ``focus`` command (argparse's exit 2).
"""

import json
import os
import sys
import time

VERSION = "brain 0.7.1" if os.environ.get("FAKE_OLD") == "1" else "brain 0.8.0"


def main(argv):
    sys.stdout.reconfigure(encoding="utf-8")   # as the engine does: its JSON is UTF-8
    sys.stdin.reconfigure(encoding="utf-8")
    if argv[:1] == ["--version"]:
        print(VERSION)
        return 0
    if "--root" in argv:
        i = argv.index("--root")
        argv = argv[:i] + argv[i + 2:]
    if argv[:1] == ["queue"]:
        time.sleep(float(os.environ.get("FAKE_SLEEP") or 0))
        code = int(os.environ.get("FAKE_QUEUE_EXIT") or 0)
        if code:
            print("brain: queue: the registry is unreadable", file=sys.stderr)
            return code
        with open(os.environ["FAKE_QUEUE"], encoding="utf-8") as fh:
            sys.stdout.write(fh.read())
        return 0
    if argv[:1] == ["focus"]:
        if os.environ.get("FAKE_OLD") == "1":
            print("usage: brain [-h] ...\nbrain: error: argument cmd: invalid choice: 'focus' (choose from 'record', "
                  "'item')", file=sys.stderr)
            return 2
        if "--help" in argv:
            print("usage: brain focus record [-h] [--at AT] [--json] [source]")
            return 0
        line = json.loads(sys.stdin.read())
        path = os.environ["FAKE_LEDGER"]
        seen = set()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                seen = {json.loads(raw)["event_id"] for raw in fh if raw.strip()}
        status = "duplicate" if line["event_id"] in seen else "recorded"
        if status == "recorded":
            line["recorded_at"] = "2026-01-01T09:00:00.000Z"
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        print(json.dumps({"v": 1, "event_id": line["event_id"], "status": status, "file": path}))
        return 0
    print(f"brain: error: unexpected {argv}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
