from pathlib import Path

import pytest
from pydantic import ValidationError

from app.domain import GenerationSettings, QuestionItem, effective_settings
from app.parser import parse_text, serialize_items


def test_plain_questions_preserve_paragraphs_and_create_stable_sequential_ids():
    result = parse_text("Q: Where do you live?\nA: I live in Qingpu.\nIt is quiet.\n\nThe lake is beautiful.\n\nQ: Do you like it?\nA: Yes.")
    assert result.valid
    assert [item.id for item in result.items] == ["q0001", "q0002"]
    assert result.items[0].answer == "I live in Qingpu.\nIt is quiet.\n\nThe lake is beautiful."
    assert result.items[1].topic == "未分组"
    assert result.items[0].source_lines["answer"] == 2
    assert result.model_dump()["valid"] is True


def test_bom_windows_newlines_fullwidth_colons_case_and_metadata_inheritance():
    result = parse_text("\ufefftopic：家乡\r\npArT：１\r\nq：Where?\r\na：Here.\r\n\r\nQ: Why?\r\nA: It is calm.")
    assert result.valid
    assert [(item.topic, item.part) for item in result.items] == [("家乡", 1), ("家乡", 1)]
    assert result.items[0].source_lines == {"topic": 1, "part": 2, "question": 3, "answer": 4}


def test_cues_inline_bullets_and_next_question_do_not_inherit():
    result = parse_text("Part: 2\nQ: Describe a trip.\nCues: Where you went\n- Who you met\n2. Why you liked it\nA: I went to a lake.\nQ: Why travel?\nA: To relax.")
    assert result.valid
    assert result.items[0].cues == ["Where you went", "Who you met", "Why you liked it"]
    assert result.items[1].cues == []
    assert result.items[1].part == 2


@pytest.mark.parametrize("text,line,fragment", [
    ("Q:\nA: Yes.", 1, "缺少问题"),
    ("A: Here.", 1, "前缺少 Q:"),
    ("Q: Why?\nA: Yes.\nA: Again.", 3, "重复出现 A:"),
    ("Q: Why?\nA: Yes.\nCues:\n- How", 3, "必须位于"),
    ("Part: 4\nQ: Why?\nA: Yes.", 1, "只填写"),
    ("Q: Why?\nCues:\nA: Yes.", 2, "没有提示点"),
    ("Q: Why?\nCues:\n-\n- How\nA: Yes.", 3, "只有项目符号"),
    ("Q: Why?\nCues: How\nCues: Who\nA: Yes.", 3, "重复出现 Cues:"),
    ("Question: Why?\nA: Yes.", 1, "未识别"),
    ("A stray introduction\nQ: Why?\nA: Yes.", 1, "不属于任何题目"),
])
def test_errors_have_actionable_line_numbers(text, line, fragment):
    result = parse_text(text)
    assert not result.valid
    assert any(issue.line == line and fragment in issue.message for issue in result.issues)


def test_content_notes_can_be_saved_but_are_reported_separately():
    result = parse_text("Topic: 家乡\nQ: Where?\nA: [TODO]\nQ: Why?\nA: 这里需要确认")
    assert result.valid
    assert result.issues == []
    assert any(issue.item_id == "q0001" and "标记" in issue.message for issue in result.content_issues)
    assert any(issue.item_id == "q0002" and "中文" in issue.message for issue in result.content_issues)


def test_explicit_empty_answer_is_a_valid_pending_draft():
    result = parse_text("Q: Why?\nA:\n\nQ: Where?\nA:   \n")
    assert result.valid
    assert [item.answer for item in result.items] == ["", ""]
    assert [item.source_lines["answer"] for item in result.items] == [2, 5]
    assert parse_text(serialize_items(result.items)).valid


def test_answer_label_is_optional_at_question_metadata_and_file_boundaries():
    text = "Topic: Home\nPart: 1\nQ: First?\nMore detail?\nQ: Second?\nA:\nTopic: Travel\nPart: 2\nQ: Describe a journey.\nCues:\n- Where\n- Who\nPart: 3\nQ: Why travel?\nA: To learn.\nQ: Last?"
    result = parse_text(text)
    assert result.valid and not result.issues
    assert [(i.question, i.answer) for i in result.items] == [
        ("First?\nMore detail?", ""), ("Second?", ""),
        ("Describe a journey.", ""), ("Why travel?", "To learn."), ("Last?", "")]
    assert result.items[2].cues == ["Where", "Who"]
    assert [i.part for i in result.items] == [1, 1, 2, 3, 3]
    assert result.items[2].topic == "Travel"
    assert "answer" not in result.items[0].source_lines
    assert result.items[1].source_lines["answer"] == 6


def test_unlabelled_body_is_question_continuation_not_a_guessed_answer():
    result = parse_text("Q: Where do you live?\nI live in a city.\n\nQ: Next question?")
    assert result.valid
    assert result.items[0].question == "Where do you live?\nI live in a city."
    assert all(i.answer == "" for i in result.items)


def test_body_warning_locations_include_empty_header_and_cue_line():
    result = parse_text("Q: Why?\nCues:\n- English cue\n- 中文提示\nA:\n\n待确认")
    assert any(issue.line == 4 and "中文" in issue.message for issue in result.content_issues)
    assert any(issue.line == 7 and "中文" in issue.message for issue in result.content_issues)


def test_blank_metadata_resets_and_serialization_roundtrip():
    items = [
        QuestionItem(id="stable-10", topic="Travel", part=2, question="Describe a trip.\nTell me more.", cues=["Where", "Who"], answer="First paragraph.\n\nSecond paragraph."),
        QuestionItem(id="stable-20", question="Why?", answer="For fun."),
        QuestionItem(id="stable-30", topic="Home", part=1, question="Where?", answer="Here."),
    ]
    text = serialize_items(items)
    assert "Topic: \nPart: \n" in text
    result = parse_text(text)
    assert result.valid
    for expected, actual in zip(items, result.items):
        assert (actual.topic, actual.part, actual.question, actual.cues, actual.answer) == (expected.topic, expected.part, expected.question, expected.cues, expected.answer)


def test_empty_document_does_not_validate():
    result = parse_text("\ufeff\n   \n")
    assert not result.valid and not result.items
    assert result.issues[0].line == 1
    assert serialize_items([]) == ""


def test_mutable_defaults_are_independent_and_settings_are_constrained():
    first = QuestionItem(id="a", question="Why?", answer="Yes.")
    second = QuestionItem(id="b", question="Why?", answer="Yes.")
    first.cues.append("Where")
    first.pronunciations["AI"] = "A I"
    first.source_lines["answer"] = 2
    assert second.cues == [] and second.pronunciations == {} and second.source_lines == {}
    assert GenerationSettings().mode == "auto"
    assert GenerationSettings(mode="questions").mode == "questions"
    for bad in ({"speed": 0.5}, {"pause_seconds": 2}, {"question_voice": "other"}, {"extra": "ignored"}, {"mode": "both"}):
        with pytest.raises(ValidationError):
            GenerationSettings(**bad)


def test_effective_settings_resolve_per_item_and_preserve_legacy_record_meaning():
    original = GenerationSettings()
    answered = QuestionItem(id="answer", question="Why?", answer="Yes.")
    blank = answered.model_copy(update={"answer": " \n\t"})
    assert effective_settings(answered, original).mode == "qa"
    assert effective_settings(blank, original).mode == "questions"
    assert original.mode == "auto"
    assert effective_settings(answered, {"mode": "questions"}).mode == "questions"
    assert effective_settings(blank, GenerationSettings(mode="qa")).mode == "qa"


@pytest.mark.parametrize("filename", ["简单问答模板.txt", "Part2提示点模板.txt"])
def test_shipped_question_templates_parse(filename):
    text = (Path(__file__).parents[1] / "assets" / "templates" / filename).read_text(encoding="utf-8")
    assert parse_text(text).valid
