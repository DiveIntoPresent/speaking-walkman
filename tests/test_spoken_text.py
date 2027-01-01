"""Speech-only slash alternatives, protected contexts and authoritative quota."""
import itertools

import pytest

from app.domain import QuestionItem
from app.limits import apply_pronunciations, evaluate_limits, make_prompt, readiness
from app.spoken_text import LEGACY_SPOKEN_TEXT_VERSION, SPOKEN_TEXT_VERSION, alternative_spans, spoken_text


GROUPS = (
    "him/her", "he/she", "his/her", "movie/film", "shop/store/company",
    "goal/ambition", "message/email", "story/book", "occasions/events",
    "event/occasion", "cooked/made", "like/dislike", "saw/heard",
)


@pytest.mark.parametrize("group", GROUPS)
def test_supported_groups_in_every_order_have_separate_or_words(group):
    for words in itertools.permutations(group.split("/")):
        assert spoken_text("/".join(words)) == " or ".join(words)
        assert spoken_text(" / ".join(words)) == " or ".join(words)


def test_case_boundaries_and_multiple_occurrences():
    assert spoken_text("Ask Him/Her whether HE / SHE Saw/Heard it.") == "Ask Him or Her whether HE or SHE Saw or Heard it."
    assert spoken_text("his/her, (movie/film), and story/book.") == "his or her, (movie or film), and story or book."
    assert spoken_text("somehim/her him/hers hers/him him/her2 xhim/her") == "somehim/her him/hers hers/him him/her2 xhim/her"
    assert spoken_text("him/her/company he/she/she him/\nher") == "him/her/company he/she/she him/\nher"


@pytest.mark.parametrize("text", [
    "https://example.com/him/her", "http://he/she", "www.example.com/he/she",
    "file:him/her", "email he/she@example.com", "person@example.com/story/book",
    "2026/10/27", "1/2", "3/4", "km/h", "m/s", "mg/L", "AC/DC", "AI/ML",
    r"C:\work\him/her", "C:/work/him/her", "C:him/her", r"\\server\him/her",
    "/him/her", "./him/her", "../story/book", "~/story/book", "dir/him/her",
    "him/her.txt", "he/she.json.", '"him/her.txt"', "'story/book.txt'", "(he/she.json)",
    "example.com/him/her", "example.txt/he/she",
    '"C:/long folder/him/her"', "'C:/long folder/him/her'",
    "`him/her`", "```\nhim/her\n```", "yes/no", "summer/winter", "and/or",
])
def test_technical_unknown_and_code_slashes_are_not_automatically_interpreted(text):
    assert spoken_text(text) == apply_pronunciations(text, {})


def test_only_unprotected_occurrences_change():
    source = "Ask him/her. See https://example.com/him/her or `he/she`; then ask he/she."
    assert spoken_text(source) == "Ask him or her. See https://example.com/him/her or `he/she`; then ask he or she."


def test_atomic_option_ranges_keep_exact_source_coordinates_and_protected_contexts():
    text = "Ask him / her. See https://example.com/he/she; then shop / store / company."
    spans = alternative_spans(text)
    assert [text[start:stop] for start, stop in spans] == ["him / her", "shop / store / company"]
    assert spans[0] == (text.index("him / her"), text.index("him / her") + len("him / her"))
    assert alternative_spans("`him / her` ./he/she him/her.txt") == []


def test_atomic_ranges_include_known_expression_independently_of_manual_override():
    text = " ".join(["word"] * 44) + " him / her."
    spans = alternative_spans(text)
    assert len(spans) == 1 and text[slice(*spans[0])] == "him / her"
    assert spoken_text(text, {"him / her": "a person"}).endswith("a person.")


def test_no_candidates_skip_protected_pattern_scanning(monkeypatch):
    import app.spoken_text as module
    class ForbiddenScan:
        def finditer(self, text):
            raise AssertionError("Unrelated text must not scan context patterns")
    monkeypatch.setattr(module, "_PROTECTED", (ForbiddenScan(),))
    assert alternative_spans("a" * 200_000 + " yes/no") == []


def test_large_ordinary_token_with_one_option_is_processed_without_token_backtracking():
    prefix = "a" * 200_000
    assert spoken_text(prefix + " him/her") == prefix + " him or her"


def test_manual_expression_overrides_and_word_rules_are_applied_once():
    assert spoken_text("him/her", {"him/her": "the person"}) == "the person"
    assert spoken_text("him/her", {"her": "hur"}) == "him or hur"
    assert spoken_text("him/her", {"him": "hum", "her": "hur"}) == "hum or hur"
    assert spoken_text("shop/store/company", {"shop/store": "business"}) == "business or company"
    assert spoken_text("him/her", {"him/her": "story/book"}) == "story/book"
    assert spoken_text("him/her", {"him/her": "the person", "the person": "changed"}) == "the person"
    assert spoken_text("him/her", {"him/her": "exact custom", "her": "hur"}) == "exact custom"
    assert spoken_text("him / her", {"him / her": "a person"}) == "a person"
    with pytest.raises(ValueError):
        spoken_text("him/her", {"": "invalid"})


def test_legacy_profile_stays_literal_and_unknown_profile_is_rejected():
    source, rules = "Ask him/her about AI.", {"AI": "A I"}
    assert spoken_text(source, rules, version=LEGACY_SPOKEN_TEXT_VERSION) == apply_pronunciations(source, rules)
    assert apply_pronunciations("him/her", {}) == "him/her"
    with pytest.raises(ValueError):
        spoken_text(source, version="unknown")
    with pytest.raises(ValueError):
        evaluate_limits([], spoken_text_version="unknown")


def test_prompt_answer_and_readiness_share_actual_counts_without_changing_source():
    item = QuestionItem(id="one", question="Describe him/her.", cues=["What he/she does"], answer="Tell him/her.")
    before = item.model_dump()
    assert "him/her" in make_prompt(item)
    assert "him or her" in make_prompt(item, adjusted=True)
    assert "he or she" in make_prompt(item, adjusted=True)
    report = evaluate_limits([item])
    assert report.per_item[0].adjusted.prompt_words == report.per_item[0].original.prompt_words + 2
    assert report.per_item[0].adjusted.answer_words == report.per_item[0].original.answer_words + 1
    summary = readiness([item])
    assert summary["item_usage"][item.id] == report.per_item[0].model_dump()
    assert summary["spoken_text_version"] == SPOKEN_TEXT_VERSION
    assert item.model_dump() == before


def test_expanded_input_crossing_trial_boundary_is_rejected_but_legacy_stays_valid():
    item = QuestionItem(id="one", question="Why?", answer=" ".join(["word"] * 298) + " him/her")
    current = evaluate_limits([item])
    legacy = evaluate_limits([item], spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION)
    assert current.per_item[0].original.answer_words == 300
    assert current.per_item[0].adjusted.answer_words == 301
    assert not current.valid and legacy.valid
