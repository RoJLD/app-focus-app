# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The three messages of the focus app (ADR-001 v1.1.0) and the connector's error codes.

The schema file beside this module (``canonical_focus_task.schema.json``) is the contract: ``canonical_focus_task``,
``session_outcome_event`` and ``active_session_lease`` under ``$defs``. :func:`validate` checks a message against one
of them with the subset of JSON Schema 2020-12 the file uses (type, required, properties, items, enum, const,
minimum, maximum, minLength, pattern, format uuid/date/date-time/uri, ``$ref`` to ``#/$defs/...``), so the connector
needs no third-party package; the tests check the same messages with ``jsonschema`` too when it is installed.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

SCHEMA_VERSION = "1.1.0"
SCHEMA_FILE = Path(__file__).with_name("canonical_focus_task.schema.json")
TASK, EVENT, LEASE = "canonical_focus_task", "session_outcome_event", "active_session_lease"

# ADR-001 §5: fetchTasks 0x01-0x03, applyOutcome 0x04-0x05.
SCHEMA_MISMATCH = 0x01
AUTH_EXPIRED = 0x02
SOURCE_UNREACHABLE = 0x03
DUPLICATE_EVENT_IGNORED = 0x04
BACKLINK_NOT_FOUND = 0x05
NAMES = {
    SCHEMA_MISMATCH: "SCHEMA_MISMATCH",
    AUTH_EXPIRED: "AUTH_EXPIRED",
    SOURCE_UNREACHABLE: "SOURCE_UNREACHABLE",
    DUPLICATE_EVENT_IGNORED: "DUPLICATE_EVENT_IGNORED",
    BACKLINK_NOT_FOUND: "BACKLINK_NOT_FOUND",
}


def error(code: int, message: str) -> dict:
    """The body of a refusal or a notice: ``{"code", "name", "message"}``."""
    return {"code": code, "name": NAMES[code], "message": message}


@lru_cache(maxsize=1)
def schema() -> dict:
    return json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))


_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_DATE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
_URI = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:\S+$")
_FORMATS = {"uuid": _UUID, "date": _DATE, "date-time": _DATETIME, "uri": _URI}


def _type_ok(value, name: str) -> bool:
    if name == "null":
        return value is None
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "string":
        return isinstance(value, str)
    if name == "array":
        return isinstance(value, list)
    if name == "object":
        return isinstance(value, dict)
    return False


def _show(value) -> str:
    return json.dumps(value)[:60]


def _check_number(value, node: dict, where: str) -> list[str]:
    out = []
    if "minimum" in node and value < node["minimum"]:
        out.append(f"{where}: {value} is below {node['minimum']}")
    if "maximum" in node and value > node["maximum"]:
        out.append(f"{where}: {value} is above {node['maximum']}")
    return out


def _check_string(value: str, node: dict, where: str) -> list[str]:
    out = []
    if "minLength" in node and len(value) < node["minLength"]:
        out.append(f"{where}: shorter than {node['minLength']}")
    if "pattern" in node and not re.search(node["pattern"], value):
        out.append(f"{where}: does not match {node['pattern']}")
    fmt = _FORMATS.get(node.get("format", ""))
    if fmt is not None and not fmt.match(value):
        out.append(f"{where}: {_show(value)} is not a {node['format']}")
    return out


def _children(value, node: dict, where: str):
    """The (value, schema, where) of what ``value`` contains, and the required keys it lacks."""
    missing, kids = [], []
    if isinstance(value, dict):
        missing = [f"{where}: {k} is required" for k in node.get("required", []) if k not in value]
        kids = [(value[k], sub, f"{where}.{k}") for k, sub in node.get("properties", {}).items() if k in value]
    elif isinstance(value, list) and "items" in node:
        kids = [(item, node["items"], f"{where}[{i}]") for i, item in enumerate(value)]
    return missing, kids


def _resolve(node: dict, root: dict) -> dict:
    while "$ref" in node:
        ref = node["$ref"]
        if not ref.startswith("#/$defs/"):
            raise ValueError(f"unsupported $ref {ref}")
        node = root["$defs"][ref[len("#/$defs/"):]]
    return node


def _check(value, node: dict, root: dict, where: str, errors: list[str]) -> None:
    node = _resolve(node, root)
    types = node.get("type")
    names = types if isinstance(types, list) else [types] if types else []
    if names and not any(_type_ok(value, n) for n in names):
        errors.append(f"{where}: {_show(value)} is not of type {'/'.join(names)}")
        return
    if "const" in node and value != node["const"]:
        errors.append(f"{where}: must be {json.dumps(node['const'])}")
    if "enum" in node and value not in node["enum"]:
        errors.append(f"{where}: {_show(value)} is not one of {', '.join(map(str, node['enum']))}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        errors.extend(_check_number(value, node, where))
    if isinstance(value, str):
        errors.extend(_check_string(value, node, where))
    missing, kids = _children(value, node, where)
    errors.extend(missing)
    for child, sub, at in kids:
        _check(child, sub, root, at, errors)


def validate(message, kind: str) -> list[str]:
    """The ways ``message`` breaks ``$defs/<kind>`` of the contract; empty when it holds. A key the schema does not
    name is allowed (the file declares no ``additionalProperties``): a reader ignores it."""
    root = schema()
    errors: list[str] = []
    _check(message, root["$defs"][kind], root, kind, errors)
    return errors
