# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""A workbook of multiple-choice questions read as revision cards, with the standard library only (an ``.xlsx`` is a
zip of XML parts), and never written.

The layout it reads (:class:`Layout`, the defaults): one row per question, the question's id in column A (a whole
number), its text in B, its choices in C, D and E, and the right choice marked by its cell's fill colour (a light
green, ``FFD6E3BC``). Any other row (a title, the header) is not a question and is passed over. A question it cannot
turn into a card without guessing is **skipped**, with its reason: fewer than two choices, no choice marked, more
than one marked, or an id seen twice.

A card's ``prompt`` is the question then its choices lettered A, B, C; its ``answer`` the right one's letter and text;
its ``hash`` a digest of both, so that the deck notices a question changed in the workbook.
"""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

M = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS = {"m": M}

ONE_CHOICE = "fewer than two choices"
NO_ANSWER = "no choice marked right"
TWO_ANSWERS = "more than one choice marked right"
DUPLICATE_ID = "an id seen twice"


class WorkbookError(Exception):
    """The file is not a workbook this reader reads (missing, not a zip, no such sheet, broken XML)."""


@dataclass(frozen=True)
class Layout:
    id_col: str = "A"
    question_col: str = "B"
    choice_cols: tuple[str, ...] = ("C", "D", "E")
    answer_fill: str = "FFD6E3BC"


@dataclass
class Card:
    card_id: str
    prompt: str
    answer: str
    hash: str


@dataclass
class Read:
    cards: list[Card] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)
    sheet: str = ""


def _text(node) -> str:
    return "".join(t.text or "" for t in node.iter(f"{{{M}}}t"))


def _part(z: zipfile.ZipFile, name: str):
    try:
        return ET.fromstring(z.read(name))
    except KeyError:
        return None


def _fills(z: zipfile.ZipFile) -> list[str | None]:
    """The fill colour (ARGB) of each cell style, by style index."""
    styles = _part(z, "xl/styles.xml")
    if styles is None:
        return []
    fills = []
    for fill in styles.findall("m:fills/m:fill", NS):
        fg = fill.find(".//m:fgColor", NS)
        fills.append(fg.get("rgb").upper() if fg is not None and fg.get("rgb") else None)
    out = []
    for xf in styles.findall("m:cellXfs/m:xf", NS):
        i = int(xf.get("fillId", 0))
        out.append(fills[i] if i < len(fills) else None)
    return out


def _sheet_part(z: zipfile.ZipFile, sheet: str | None) -> tuple[str, str]:
    wb = _part(z, "xl/workbook.xml")
    rels = _part(z, "xl/_rels/workbook.xml.rels")
    if wb is None or rels is None:
        raise WorkbookError("no workbook part: not an .xlsx")
    targets = {r.get("Id"): r.get("Target", "") for r in rels}
    sheets = wb.findall("m:sheets/m:sheet", NS)
    if not sheets:
        raise WorkbookError("the workbook has no sheet")
    chosen = sheets[0] if sheet is None else next((s for s in sheets if s.get("name") == sheet), None)
    if chosen is None:
        names = ", ".join(s.get("name", "?") for s in sheets)
        raise WorkbookError(f"no sheet {sheet!r} (sheets: {names})")
    target = targets.get(chosen.get(f"{{{REL}}}id"), "").lstrip("/")
    return chosen.get("name", ""), target if target.startswith("xl/") else "xl/" + target


def _rows(z: zipfile.ZipFile, part: str, shared: list[str], fills: list[str | None]):
    """Each row as ``{column: (text, fill)}``."""
    root = _part(z, part)
    if root is None:
        raise WorkbookError(f"the sheet's part {part} is missing")
    for row in root.iter(f"{{{M}}}row"):
        cells = {}
        for c in row.findall("m:c", NS):
            col = "".join(ch for ch in c.get("r", "") if ch.isalpha())
            v, kind = c.find("m:v", NS), c.get("t")
            if kind == "s" and v is not None:
                text = shared[int(v.text)]
            elif kind == "inlineStr":
                inline = c.find("m:is", NS)
                text = _text(inline) if inline is not None else ""
            else:
                text = (v.text or "") if v is not None else ""
            s = int(c.get("s", 0))
            cells[col] = (text.strip(), fills[s] if s < len(fills) else None)
        yield cells


def _id(text: str) -> str | None:
    """A question id: a whole number, written ``12`` or ``12.0``."""
    m = re.fullmatch(r"(\d+)(?:\.0+)?", text)
    return str(int(m.group(1))) if m and int(m.group(1)) > 0 else None


def _question(text: str, qid: str) -> str:
    """The question without the ``<id> - `` it often starts with."""
    return re.sub(rf"^{qid}\s*[-–.)]\s*", "", text).strip()


def card_hash(prompt: str, answer: str) -> str:
    return hashlib.sha256(f"{prompt}\n\x1f\n{answer}".encode()).hexdigest()[:16]


def _row_card(cells: dict, layout: Layout, seen: set[str]) -> Card | str | None:
    """A row's card, the reason it is skipped, or None when it is not a question at all."""
    qid = _id(cells.get(layout.id_col, ("", None))[0])
    question = cells.get(layout.question_col, ("", None))[0]
    if qid is None or not question:
        return None
    choices = [cells.get(c, ("", None)) for c in layout.choice_cols]
    choices = [(text, fill) for text, fill in choices if text]
    right = [i for i, (_, fill) in enumerate(choices) if fill == layout.answer_fill.upper()]
    duplicate = qid in seen
    seen.add(qid)
    if duplicate:
        return DUPLICATE_ID
    if len(choices) < 2:
        return ONE_CHOICE
    if len(right) != 1:
        return NO_ANSWER if not right else TWO_ANSWERS
    letters = [chr(ord("A") + i) for i in range(len(choices))]
    prompt = _question(question, qid) + "\n\n" + "\n".join(
        f"{letter}. {text}" for letter, (text, _) in zip(letters, choices))
    answer = f"{letters[right[0]]}. {choices[right[0]][0]}"
    return Card(f"q{qid}", prompt, answer, card_hash(prompt, answer))


def _open(path: str | Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(path)
    except FileNotFoundError as exc:
        raise WorkbookError(f"{path}: not found") from exc
    except (OSError, zipfile.BadZipFile) as exc:
        raise WorkbookError(f"{path}: not readable as an .xlsx ({exc})") from exc


def read_mcq(path: str | Path, sheet: str | None = None, layout: Layout = Layout()) -> Read:
    """The cards of the sheet ``sheet`` (the first one by default) of the workbook ``path``, read only."""
    with _open(path) as z:
        try:
            ss = _part(z, "xl/sharedStrings.xml")
            shared = [_text(si) for si in ss.findall("m:si", NS)] if ss is not None else []
            name, part = _sheet_part(z, sheet)
            out, seen = Read(sheet=name), set()
            for cells in _rows(z, part, shared, _fills(z)):
                got = _row_card(cells, layout, seen)
                if isinstance(got, Card):
                    out.cards.append(got)
                elif got is not None:
                    out.skipped[got] = out.skipped.get(got, 0) + 1
        except (KeyError, ValueError, ET.ParseError, zipfile.BadZipFile) as exc:
            raise WorkbookError(f"{path}: {exc}") from exc
    return out
