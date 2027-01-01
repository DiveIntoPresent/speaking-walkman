import json

import pytest

from app.domain import QuestionItem
from app.limits import apply_pronunciations, count_words, evaluate_limits, make_prompt, normalize_text, readiness, validate_project_items


def item(*, identifier="q0001", question="Why?", answer="Yes.", cues=None, pronunciations=None):
    return QuestionItem(id=identifier, question=question, answer=answer, cues=cues or [], pronunciations=pronunciations or {}, source_lines={"question": 4, "answer": 6})


def words(number):
    return " ".join(["word"] * number)


def test_normalization_and_unicode_word_boundaries():
    assert normalize_text("\ufeff  Cafe\u0301\r\n\tTwo   words\r\n\r\n End  ") == "Café\nTwo words\n\nEnd"
    assert count_words("can't rock’n’roll AI-powered café naïve 2026 UTF_8") == 9
    assert count_words("word,word;word/word—word") == 5
    assert count_words("Émilie’s résumé") == 2
    assert count_words("!!!") == 0


def test_prompts_include_cues_and_exactly_one_introduction():
    plain = item(question="Describe a journey.", cues=["Where you went", "Why you liked it"])
    assert make_prompt(plain) == "Describe a journey.\nYou should say:\nWhere you went\nWhy you liked it"
    already = plain.model_copy(update={"question": "Describe a journey. You should say:"})
    assert make_prompt(already).count("You should say:") == 1
    assert "Topic" not in make_prompt(plain)


def test_literal_bounded_longest_replacements_do_not_cascade():
    adjusted = apply_pronunciations("AI and RAIL in Qingpu Shanghai, Qingpu; AI-powered.", {"AI": "A I", "A I": "changed", "Qingpu": "Ching poo", "Qingpu Shanghai": "Ching poo Shang high"})
    assert adjusted == "A I and RAIL in Ching poo Shang high, Ching poo; A I-powered."
    assert apply_pronunciations("U.S. news", {"U.S.": "U S"}) == "U S news"
    with pytest.raises(ValueError):
        apply_pronunciations("text", {"": "new"})


@pytest.mark.parametrize("section,maximum", [("question", 120), ("answer", 300)])
def test_per_item_exact_word_boundary_and_over(section, maximum):
    base = item(**{section: words(maximum)})
    assert evaluate_limits([base]).valid
    excessive = base.model_copy(update={section: words(maximum + 1)})
    report = evaluate_limits([excessive])
    assert not report.valid
    assert any(issue.item_id == base.id and "超出 1 词" in issue.message for issue in report.issues)


def test_cue_intro_is_counted_in_prompt_allowance():
    allowed = item(question="Describe.", cues=[words(116)])
    assert evaluate_limits([allowed]).per_item[0].original.prompt_words == 120
    assert evaluate_limits([allowed]).valid
    assert not evaluate_limits([item(question="Describe.", cues=[words(117)])]).valid


def test_total_exact_word_limit_and_plus_one():
    questions = [item(identifier="one", question=words(100), answer=words(200)), item(identifier="two", question=words(100), answer=words(200))]
    assert evaluate_limits(questions).valid
    questions[1].answer += " extra"
    report = evaluate_limits(questions)
    assert not report.valid
    assert report.totals.original.total_words == 601
    assert any("共 601 词" in issue.message for issue in report.issues)


def test_character_limit_blocks_long_strings_without_spaces():
    allowed = item(question="What?", answer="a" * 5994)
    assert evaluate_limits([allowed]).totals.original.characters == 6000
    assert evaluate_limits([allowed]).valid
    allowed.answer += "a"
    report = evaluate_limits([allowed])
    assert not report.valid
    assert any("6001 字符" in issue.message for issue in report.issues)


def test_original_and_actual_synthesis_are_both_checked():
    expanded = item(answer="AI", pronunciations={"AI": words(301)})
    report = evaluate_limits([expanded])
    assert not report.valid
    assert report.per_item[0].original.answer_words == 1
    assert report.per_item[0].adjusted.answer_words == 301
    assert any("读音调整后答案" in issue.message for issue in report.issues)
    reduced = item(answer=words(301), pronunciations={words(301): "Fine."})
    assert not evaluate_limits([reduced]).valid


def test_trial_item_count_and_full_item_count():
    assert evaluate_limits([item(identifier=str(index)) for index in range(3)]).valid
    assert not evaluate_limits([item(identifier=str(index)) for index in range(4)]).valid
    assert evaluate_limits([item(identifier=str(index)) for index in range(1000)], edition="full").valid
    assert not evaluate_limits([item(identifier=str(index)) for index in range(1001)], edition="full").valid
    with pytest.raises(ValueError):
        evaluate_limits([item()], edition="invented")


def test_empty_duplicate_blank_cue_control_and_unspoken_notes_are_rejected():
    assert not evaluate_limits([]).valid
    assert not evaluate_limits([item(), item()]).valid
    for invalid in (item(question=""), item(answer="!!!"), item(question="???"), item(cues=[""]), item(cues=["---"]), item(answer="Hello\x00world"), item(answer="[TODO]"), item(answer="Needs 待确认")):
        report = evaluate_limits([invalid])
        assert not report.valid, invalid
    assert not evaluate_limits([item(pronunciations={"Yes": "需要确认"})]).valid
    assert not evaluate_limits([item(pronunciations={"Yes": ""})]).valid


def test_json_contract_contains_counts_valid_and_item_locations():
    report = evaluate_limits([item(answer=words(301))])
    restored = json.loads(report.model_dump_json())
    assert restored["valid"] is False
    assert restored["totals"]["adjusted"]["answer_words"] == 301
    assert restored["per_item"][0]["item_id"] == "q0001"
    assert any(issue["line"] == 6 for issue in restored["issues"])


def test_questions_mode_ignores_unspoken_answers_and_counts_only_prompt():
    for answer in ("", "[TODO] 待确认", words(1001), "a" * 6001):
        question = item(question="Describe a trip.", cues=["Where you went", "Who you met"], answer=answer)
        report = evaluate_limits([question], mode="questions")
        assert report.valid
        assert report.per_item[0].original.answer_words == 0
        assert report.totals.original.characters == len(make_prompt(question))
        assert report.totals.original.total_words == count_words(make_prompt(question))
        assert report.totals.original == report.totals.adjusted
    assert not evaluate_limits([item(answer="")], mode="qa").valid
    with pytest.raises(ValueError):
        evaluate_limits([item()], mode="unknown")


def test_questions_mode_keeps_prompt_and_adjusted_quota_checks():
    assert evaluate_limits([item(question=words(120), answer="")], mode="questions").valid
    assert not evaluate_limits([item(question=words(121), answer="")], mode="questions").valid
    assert evaluate_limits([item(question="a" * 6000, answer="")], mode="questions").valid
    assert not evaluate_limits([item(question="a" * 6001, answer="")], mode="questions").valid
    expanded = item(question="AI", answer="", pronunciations={"AI": words(121)})
    report = evaluate_limits([expanded], mode="questions")
    assert not report.valid and report.per_item[0].adjusted.prompt_words == 121
    assert not evaluate_limits([item(question="问题", answer="")], mode="questions").valid
    assert not evaluate_limits([item(identifier=str(index), answer="") for index in range(4)], mode="questions").valid


def test_structural_validation_allows_pending_and_unready_drafts_but_not_bad_structure():
    assert validate_project_items([item(answer=""), item(identifier="other", answer="[TODO] 中文")]).valid
    for candidate in (item(identifier="../escape"), item(question=""), item(cues=[""]),
                      item(answer="First.\nQ: Hidden new question?"), item(question="First?\nTopic: Hidden"),
                      item(cues=["Where\nA: Hidden"])):
        assert not validate_project_items([candidate]).valid
    assert not validate_project_items([item(), item()]).valid
    assert not validate_project_items([]).valid
    assert validate_project_items([item(identifier=str(index), answer="") for index in range(1000)]).valid
    assert not validate_project_items([item(identifier=str(index), answer="") for index in range(1001)]).valid
    assert not validate_project_items([item(answer="a" * 2_000_001)]).valid


def test_readiness_separates_pending_state_from_content_errors_and_suggests_within_total():
    pending = [item(identifier=str(index), answer="") for index in range(8)]
    qa = readiness(pending)
    assert qa["pending_answer_count"] == 8 and qa["ready_count"] == 8
    assert qa["content_issues"] == []
    assert qa["item_issues"] == {}
    assert qa["qa_count"] == 0 and qa["question_only_count"] == 8
    assert qa["question_only_summary"]["count"] == 8
    assert qa["question_only_summary"]["items"][0] == {"id": "0", "line": 4, "question": "Why?", "topic": "未分组"}
    questions = readiness(pending, mode="questions")
    assert questions["pending_answer_count"] == 8 and questions["ready_count"] == 8
    assert questions["suggested_ids"] == ["0", "1", "2"]
    assert readiness(pending, "full", "questions")["suggested_count"] == 8
    candidates = [item(identifier="large", question=words(121)),
                  item(identifier="one", question=words(100), answer=words(200)),
                  item(identifier="two", question=words(100), answer=words(200)),
                  item(identifier="three")]
    summary = readiness(candidates)
    assert summary["ready_ids"] == ["one", "two", "three"]
    assert summary["suggested_ids"] == ["one", "two"]
    assert summary["content_issues"] and "large" in summary["item_issues"]


def test_auto_limits_count_answers_only_where_present_and_keep_combined_allowance():
    rows = [item(identifier="one", question=words(100), answer=words(300)),
            item(identifier="two", question=words(100), answer=""),
            item(identifier="three", question=words(100), answer=" \n")]
    report = evaluate_limits(rows)
    assert report.valid and report.totals.original.total_words == 600
    assert [r.original.answer_words for r in report.per_item] == [300, 0, 0]
    rows[2].question += " extra"
    assert not evaluate_limits(rows).valid
    rows[2].question = "AI"
    rows[2].pronunciations = {"AI": words(121)}
    adjusted = evaluate_limits(rows)
    assert not adjusted.valid and adjusted.per_item[2].adjusted.prompt_words == 121


def test_auto_readiness_is_based_on_answers_with_stable_group_locations():
    rows = [item(identifier="one", answer=""), item(identifier="two", answer="Yes."),
            item(identifier="three", answer="\t\n")]
    result = readiness(rows)
    assert result["qa_count"] == 1 and result["question_only_count"] == 2
    assert result["ready_ids"] == ["one", "two", "three"]
    assert [i["id"] for i in result["question_only_summary"]["items"]] == ["one", "three"]
    assert not result["content_issues"]
