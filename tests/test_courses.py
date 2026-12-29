"""A deck on Academy courses: their flashcards read only, a schedule that survives a card added or moved, a course that
goes away, the deck command. Invented data only (a garden course)."""

import datetime as dt
import json

import pytest

from focus_connector import academy, cli, courses

DAY = dt.date(2026, 1, 1)
NOON_MS = 1_767_268_800_000          # 2026-01-01 12:00 UTC


def card(front, back="An answer"):
    return {"level": "Recall", "front": front, "back": back}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def make_course(folder, course_id="garden"):
    def lesson(lid, order, status="published"):
        return {"id": lid, "order": order, "status": status, "title": lid}
    write(folder / "course.json", {"id": course_id, "format": 2, "lessons": [
        lesson("water", 2), lesson("soil", 1), lesson("frost", 3, "planned"), lesson("tools", 4)]})
    write(folder / "quiz" / "soil.json", {"flashcards": [
        card({"fr": "Que retient l'argile ?", "en": "What does clay hold?"}, {"fr": "L'eau", "en": "Water"}),
        card({"en": "What is loam?"}, "A mix")], "questions": []})
    write(folder / "quiz" / "water.json", {"flashcards": [card("When to water?", "At dusk")], "questions": []})
    write(folder / "quiz" / "frost.json", {"flashcards": [card("Not published")], "questions": []})
    return folder


@pytest.fixture
def garden(tmp_path):
    return make_course(tmp_path / "content" / "garden")


@pytest.fixture
def lib(tmp_path, garden):
    academy.save_deck(tmp_path / "state" / "academy" / "g.json",
                      academy.new_deck("g", courses_at=[str(garden)], title="Garden", new_per_day=9))
    return academy.Library(tmp_path / "state" / "academy", lambda: NOON_MS, dt.timezone.utc)


def rate(lib, results, n=1):
    return lib.apply("g", {"event_id": f"e{n}", "ended_at_ms": NOON_MS,
                           "card_results": [{"card_id": c, "rating": r} for c, r in results]})


def test_the_published_lessons_cards_in_the_course_s_order_french_first(garden):
    read = courses.read([str(garden)])
    assert [(c.prompt, c.answer) for c in read.cards] == [
        ("Que retient l'argile ?", "L'eau"), ("What is loam?", "A mix"), ("When to water?", "At dusk")]
    assert [c.card_id.split(":")[0] for c in read.cards] == ["garden/soil", "garden/soil", "garden/water"]
    assert read.skipped == {}


def test_a_card_without_text_or_seen_twice_is_skipped_with_its_reason(garden):
    write(garden / "quiz" / "water.json", {"flashcards": [card("Q"), card("Q", "Other"), card(""), card("R", {}), "x"]})
    read = courses.read([str(garden)])
    assert [c.prompt for c in read.cards][2:] == ["Q"]
    assert read.skipped == {courses.SEEN_TWICE: 1, courses.NO_TEXT: 3}


@pytest.mark.parametrize("bad", ["../secret", "a/b", "C:\\x", "", None, 3])
def test_an_id_that_is_no_plain_name_is_refused_before_any_file_is_looked_for(tmp_path, garden, bad):
    write(garden.parent / "secret.json", {"flashcards": [card("Outside", "Not to be read")]})
    for data in ({"id": "garden", "lessons": [{"id": bad, "order": 1, "status": "published"}]}, {"id": bad, "lessons": []}):
        write(garden / "course.json", data)
        with pytest.raises(courses.CourseError, match="refused"):
            courses.read([str(garden)])


def test_half_a_character_or_a_bottomless_file_never_stops_the_reader(garden, lib):
    lib.refresh()
    quiz = garden / "quiz" / "water.json"
    quiz.write_text('{"flashcards": [{"front": "Q \\ud800", "back": "A"}]}', encoding="utf-8")
    assert courses.read([str(garden)]).skipped == {courses.NO_TEXT: 1}
    quiz.write_text('{"flashcards": ' + "[" * 200_000, encoding="utf-8")
    tasks, warnings = lib.tasks("http://x")
    assert len(tasks) == 1 and "water.json" in warnings[0]["message"]


def test_the_deck_serves_the_cards_of_several_courses_as_one_task(tmp_path, garden, lib):
    other = make_course(tmp_path / "content" / "orchard", "orchard")
    path = tmp_path / "state" / "academy" / "g.json"
    academy.save_deck(path, academy.new_deck("g", courses_at=[str(garden), str(other)]))
    tasks, warnings = lib.tasks("http://x")
    assert warnings == [] and len(tasks) == 1
    ids = [c["card_id"] for c in tasks[0]["academy_deck"]["cards"]]
    assert len(ids) == len(set(ids)) == 6       # the same questions in two courses are two cards


def test_a_card_added_before_the_others_keeps_their_schedule_and_a_changed_answer_does_not(garden, lib):
    lib.refresh()
    first, second = lib.decks["g"].cards[:2]
    assert rate(lib, [(first.card_id, 3), (second.card_id, 3)])["applied"] == 2
    quiz = json.loads((garden / "quiz" / "soil.json").read_text(encoding="utf-8"))
    quiz["flashcards"].insert(0, card("Brand new?"))
    quiz["flashcards"][2]["back"] = "A mix of three"
    write(garden / "quiz" / "soil.json", quiz)
    shown = {c["prompt"]: c["is_new"] for c in lib.tasks("http://x")[0][0]["academy_deck"]["cards"]}
    assert first.prompt not in shown                # reviewed today, due tomorrow
    assert shown["Brand new?"] and shown["What is loam?"] and shown["When to water?"]


def test_a_course_gone_or_broken_warns_and_the_cards_last_read_stay_served(garden, lib):
    assert len(lib.tasks("http://x")[0]) == 1
    quiz = garden / "quiz" / "soil.json"
    good = quiz.read_text(encoding="utf-8")
    quiz.write_text("{", encoding="utf-8")
    tasks, warnings = lib.tasks("http://x")
    assert len(tasks) == 1 and "soil.json" in warnings[0]["message"]
    quiz.write_text(good, encoding="utf-8")
    assert lib.tasks("http://x")[1] == []
    (garden / "course.json").unlink()
    tasks, warnings = lib.tasks("http://x")
    assert len(tasks) == 1 and "course.json" in warnings[0]["message"]


@pytest.mark.parametrize("source", [{"kind": "academy-course"}, {"kind": "academy-course", "paths": []},
                                    {"kind": "academy-course", "paths": [3]}, {"kind": "other", "path": "x"}])
def test_a_source_of_another_shape_is_not_a_deck(source):
    data = academy.new_deck("g", "x.xlsx")
    data["source"] = source
    with pytest.raises(academy.DeckError):
        academy.check_deck(data, "g")


def test_the_command_adds_a_deck_on_courses_and_leaves_them_as_they_are(tmp_path, garden, capsys):
    before = {p: p.read_bytes() for p in garden.rglob("*.json")}
    state = ["--state", str(tmp_path / "s")]
    add = ["deck", "add", "g", "--course", str(garden), "--course", str(garden), "--new-per-day", "2", *state]
    assert cli.main(add) == 0
    assert "3 card(s) from 1 course(s)" in capsys.readouterr().out
    deck = academy.load_deck(tmp_path / "s" / "academy" / "g.json")
    assert deck["source"] == {"kind": "academy-course", "paths": [str(garden.resolve())]} and deck["new_per_day"] == 2
    assert cli.main(["deck", "check", *state]) == 0
    assert cli.main(add) == 1                       # a deck is never replaced
    assert {p: p.read_bytes() for p in garden.rglob("*.json")} == before


def test_the_command_refuses_a_folder_that_is_no_course_and_writes_nothing(tmp_path, garden, capsys):
    state = ["--state", str(tmp_path / "s")]
    assert cli.main(["deck", "add", "g", "--course", str(tmp_path), *state]) == 1
    assert "course.json" in capsys.readouterr().err
    assert cli.main(["deck", "add", "g", "--course", str(garden), "--sheet", "S", *state]) == 1
    assert not (tmp_path / "s").exists()
    with pytest.raises(SystemExit):
        cli.main(["deck", "add", "g", "--course", str(garden), "--xlsx", "q.xlsx", *state])
