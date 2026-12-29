# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The flashcards of Academy courses read as revision cards, and never written.

A course is a folder of the Academy's ``content/`` (github.com/RoJLD/academy): ``course.json`` lists its lessons,
``quiz/<lesson>.json`` holds each lesson's ``flashcards`` (``front``, ``back``). Only published lessons are read, in
the course's order. A text is a string, or ``{"fr": ..., "en": ...}``: the French is taken, else the English.

A flashcard has no id of its own: its ``card_id`` is ``<course>/<lesson>:<digest of its front>``, so a card keeps its
schedule when others are added or moved, and a card whose question changes is a new one. Its ``hash`` covers the
answer too, as a workbook's card does. A card without a front or a back, or seen twice in a lesson, is **skipped**.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .xlsx import Card, Read

NO_TEXT = "a card without a front or a back"
SEEN_TWICE = "a card seen twice in a lesson"
ID = re.compile(r"[a-z0-9][a-z0-9-]*")     # the Academy's own rule; a lesson's id names its quiz file


class CourseError(Exception):
    """The folder is not a course this reader reads (missing, not JSON, another shape)."""


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:     # not UTF-8 and not JSON are ValueErrors
        raise CourseError(f"{path}: not readable ({exc})") from exc
    if not isinstance(data, dict):
        raise CourseError(f"{path}: a JSON object expected")
    return data


def _id(value, where: Path) -> str:
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise CourseError(f"{where}: id {value!r} refused (lowercase letters, digits and '-')")
    return value


def _text(value) -> str:
    if isinstance(value, dict):
        value = value.get("fr") or value.get("en")
    if not isinstance(value, str):
        return ""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:     # half a character (\ud800): nothing could store or send it
        return ""
    return value.strip()


def key(paths: list[str]) -> tuple:
    """What changes when a course changes on disk (OSError when a course is gone)."""
    files = []
    for folder in map(Path, paths):
        for f in [folder / "course.json", *sorted((folder / "quiz").glob("*.json"))]:
            st = f.stat()
            files.append((str(f), st.st_mtime_ns, st.st_size))
    return tuple(files)


def read(paths: list[str]) -> Read:
    """Every flashcard of the courses at ``paths``, course after course."""
    out = Read()
    for folder in map(Path, paths):
        course = _json(folder / "course.json")
        lessons = course.get("lessons")
        course_id = _id(course.get("id"), folder / "course.json")
        if not isinstance(lessons, list):
            raise CourseError(f"{folder / 'course.json'}: not a course (lessons expected)")
        published = [x for x in lessons if isinstance(x, dict) and x.get("status") == "published"]
        for lesson in sorted(published, key=lambda x: x["order"] if isinstance(x.get("order"), int) else 0):
            lesson_id = _id(lesson.get("id"), folder / "course.json")
            quiz = folder / "quiz" / f"{lesson_id}.json"
            if not quiz.exists():
                continue     # a lesson may have no quiz
            cards = _json(quiz).get("flashcards")
            if not isinstance(cards, list):
                raise CourseError(f"{quiz}: no list of flashcards")
            seen = set()
            for raw in cards:
                front, back = (_text(raw.get(k)) if isinstance(raw, dict) else "" for k in ("front", "back"))
                card_id = f"{course_id}/{lesson_id}:{_digest(front)[:12]}"
                why = NO_TEXT if not front or not back else SEEN_TWICE if card_id in seen else None
                if why:
                    out.skipped[why] = out.skipped.get(why, 0) + 1
                    continue
                seen.add(card_id)
                out.cards.append(Card(card_id, front, back, _digest(front, back)[:16]))
    return out
