# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The connector's two calls to the Brain's engine, as subprocesses (the engine's own commands, never its files).

- :func:`queue` runs ``brain [--root R] queue --all --json`` and returns the queue documents (one per project). The
  documents are the engine's declared contract ``v 1`` (its ``schemas/queue.schema.json``); a document of another
  ``v``, or of none (an engine older than the contract), raises :class:`SchemaMismatch`.
- :func:`record` hands one ledger line to ``brain focus record --json`` on stdin and returns the engine's answer
  (``status``: ``recorded`` or ``duplicate``). An engine without that command (before 0.8.0) raises
  :class:`EngineTooOld`, with the version it reports, instead of failing silently.

Every failure is an :class:`EngineError` with a message a person can act on.
"""

from __future__ import annotations

import json
import subprocess

QUEUE_V = 1             # the queue document's v this connector reads (the engine's brain.queue.V)
FOCUS_V = 1             # the focus ledger line's v it writes (the engine's brain.focus.V)
NEEDS = "0.8.0"         # the first engine release that carries both
QUEUE_TIMEOUT = 180.0   # the export takes about 20 s on a full registry
RECORD_TIMEOUT = 20.0


class EngineError(Exception):
    """The engine could not be run, or failed."""


class EngineTooOld(EngineError):
    """The installed engine lacks a command or a contract this connector needs."""


class SchemaMismatch(EngineError):
    """The engine answered in a format this connector does not read."""


class QueueTooOld(SchemaMismatch, EngineTooOld):
    """A queue without ``v``: an engine older than the queue contract."""


def _run(cmd: list[str], *, stdin: str | None, timeout: float) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, input=stdin, capture_output=True, text=True, encoding="utf-8",
                              timeout=timeout, check=False)   # the callers read the exit code themselves
    except FileNotFoundError:
        raise EngineError(f"{cmd[0]}: not found; install the Brain's engine or give its command with --brain") from None
    except subprocess.TimeoutExpired:
        raise EngineError(f"{' '.join(cmd)}: no answer within {timeout:.0f} s") from None
    except OSError as exc:
        raise EngineError(f"{cmd[0]}: {exc.strerror or exc}") from None


def _tail(text: str) -> str:
    lines = [ln for ln in (text or "").strip().splitlines() if ln.strip()]
    return lines[-1][:300] if lines else "(no message)"


def version(brain: list[str]) -> str:
    """What ``brain --version`` prints (``brain 0.8.0``), or ``unknown``."""
    try:
        out = _run([*brain, "--version"], stdin=None, timeout=30.0)
    except EngineError:
        return "unknown"
    return (out.stdout or out.stderr).strip() or "unknown"


def queue(brain: list[str], root: str = "") -> list[dict]:
    """The owner's queue across every project: the documents of ``brain queue --all --json``."""
    cmd = [*brain, *(["--root", root] if root else []), "queue", "--all", "--json"]
    out = _run(cmd, stdin=None, timeout=QUEUE_TIMEOUT)
    if out.returncode != 0:
        raise EngineError(f"brain queue --all --json: exit {out.returncode}: {_tail(out.stderr)}")
    try:
        data = json.loads(out.stdout)
    except ValueError as exc:
        raise SchemaMismatch(f"brain queue --all --json: not JSON ({exc})") from None
    docs = data if isinstance(data, list) else [data]
    for doc in docs:
        if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list):
            raise SchemaMismatch("brain queue --all --json: a document without its entries list")
        v = doc.get("v")
        if v != QUEUE_V:
            if v is None:
                raise QueueTooOld(
                    f"brain queue --json has no v: the installed engine ({version(brain)}) predates the queue "
                    f"contract; this connector needs brain >= {NEEDS}")
            raise SchemaMismatch(f"brain queue --json is v {v}; this connector reads v {QUEUE_V}")
    return docs


def record(brain: list[str], line: dict) -> dict:
    """Append ``line`` once to the owner's focus ledger: the engine's ``{"v", "event_id", "status", "file"}``."""
    # ASCII JSON (\u escapes): the engine reads it the same whatever its stdin's code page.
    out = _run([*brain, "focus", "record", "-", "--json"], stdin=json.dumps(line), timeout=RECORD_TIMEOUT)
    if out.returncode == 2 and "invalid choice: 'focus'" in (out.stderr or ""):
        raise EngineTooOld(
            f"the installed engine ({version(brain)}) has no `brain focus record`: this connector needs brain >= "
            f"{NEEDS}; the outcome stays in the app's outbox until then")
    if out.returncode != 0:
        raise EngineError(f"brain focus record: exit {out.returncode}: {_tail(out.stderr)}")
    try:
        answer = json.loads(out.stdout)
    except ValueError:
        raise SchemaMismatch(f"brain focus record --json: not JSON: {_tail(out.stdout)}") from None
    if not isinstance(answer, dict) or answer.get("status") not in ("recorded", "duplicate"):
        raise SchemaMismatch(f"brain focus record --json: unexpected answer {str(answer)[:200]}")
    return answer


def has_focus_record(brain: list[str]) -> bool:
    """Whether the installed engine has ``brain focus record`` (its help answers)."""
    try:
        out = _run([*brain, "focus", "record", "--help"], stdin=None, timeout=30.0)
    except EngineError:
        return False
    return out.returncode == 0
