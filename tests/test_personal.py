"""Nothing personal in the files git tracks: no key or token, no file of keys, no personal mail address, no path of a
person's home folder. The shapes are those of the app kit's own check (github.com/RoJLD/app-kit,
kit/web/src/testing/personal.ts). It reads today's files, not the history, and is no proof.

A line that has to stay says why, with ``personal:allow``."""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
KEY_FILE = re.compile(r"(^|/)(\.env(\.(?!example$|sample$|template$)[^/]+)?|id_(rsa|ed25519|ecdsa|dsa)|[^/]+\.(pem|key|p12|pfx|jks))$", re.IGNORECASE)
BINARY = re.compile(r"\.(png|jpe?g|gif|webp|ico|woff2?|ttf|otf|zip|gz|pdf|xlsx|db|sqlite)$", re.IGNORECASE)
NOBODY = ("user|username|name|you|me|public|default|example|shared|administrator|runneradmin|runner|node|app|site|pwuser|ubuntu|"
          "vscode|vagrant|docker|git|circleci|jovyan|ec2-user|www-data")
PERSON = rf"(?!(?i:{NOBODY})(?![\w.-]))[^\W_][\w.-]*"
SHAPES = {
    "the shape of an API key": r"(?<![A-Za-z0-9])(?:sk-ant-[\w-]{20,}|sk-proj-[\w-]{20,}|sk_live_\w{20,}|AIza[\w-]{35})",
    "the shape of a GitHub token": r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{40,})",
    "the shape of an npm token": r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}",
    "the shape of an AWS key": r"(?<![A-Z0-9])A[KS]IA[0-9A-Z]{16}(?![A-Z0-9])",
    "the shape of a Slack token": r"(?<![A-Za-z0-9])(?:xox[abeprs]|xapp)-[\w-]{20,}",
    "a private key": r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----",
    "the path of a person's home folder": rf"(?:[A-Za-z]:|(?<![\w.])/(?:mnt/)?[a-z])[\\/]+Users[\\/]+{PERSON}|(?<![\w.@~-])/(?:home|Users)/{PERSON}",
    "a personal mail address": r"(?i)[\w.+-]@(?:gmail|googlemail|live|outlook|hotmail|yahoo|icloud|me|proton|protonmail|pm|gmx|aol|yandex|"
                               r"fastmail|orange|free|sfr|laposte|wanadoo)\.[a-z]{2,}\b",
}


def personal(path: str, text: str) -> list[str]:
    """What the file holds that is somebody's, by its line, never the value."""
    found = [f"{path}: a file of keys"] if KEY_FILE.search(path) else []
    for number, line in enumerate(text.splitlines(), 1):
        if "personal:allow" not in line:
            found += [f"{path}:{number}: {what}" for what, shape in SHAPES.items() if re.search(shape, line)]
    return found


def tracked() -> list[str]:
    try:
        run = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, timeout=60, check=False)
    except FileNotFoundError:
        pytest.skip("git is not installed")
    if run.returncode and b"not a git repository" in run.stderr:
        pytest.skip("this folder is in no git repository")
    assert run.returncode == 0, run.stderr.decode()
    return [name for name in run.stdout.decode("utf-8").split("\0") if name]


def test_no_tracked_file_holds_something_personal():
    names = tracked()
    assert names
    found = []
    for name in names:
        file = ROOT / name
        if not file.is_file():  # deleted here and not committed yet
            continue
        found += personal(name, "" if BINARY.search(name) else file.read_text(encoding="utf-8"))
    assert found == []


# Written in pieces: no line of this file has the shape it looks for.
@pytest.mark.parametrize("line", ["C:" + r"\Users\someone\notes", "/home/" + "someone/notes", "/Users/" + "someone", "a.b@" + "gmail.com",
                                  "gh" + "p_" + "a1" * 18, "sk-ant-" + "a1" * 12, "-----BEGIN " + "PRIVATE KEY-----"])
def test_each_shape_is_seen(line):
    assert personal("notes.md", f"text {line} text")
    assert personal("notes.md", f"text {line} personal:allow, invented") == []


@pytest.mark.parametrize("line", ["/home/runner/work", r"C:\Users\you\focus", "a@example.org", "https://example.org/home/page"])
def test_nobody_is_left_alone(line):
    assert personal("notes.md", line) == []


def test_a_file_of_keys_is_named_by_its_name():
    assert personal("config/.env", "") and personal("server.pem", "")
    assert personal(".env.example", "") == []
