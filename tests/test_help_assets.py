"""The three-question public template remains usable without AI helpers."""
from pathlib import Path
from app.limits import evaluate_limits
from app.parser import parse_text
ASSETS = Path(__file__).resolve().parents[1] / "assets"


def test_downloadable_three_question_template_fits_every_trial_limit():
    template = (ASSETS / "templates" / "口语问答模板.txt").read_text(encoding="utf-8")
    parsed = parse_text(template)

    assert parsed.valid, [issue.model_dump() for issue in parsed.issues]
    assert [item.part for item in parsed.items] == [1, 2, 3]
    assert len(parsed.items[1].cues) == 4
    assert parsed.items[1].topic == parsed.items[2].topic
    report = evaluate_limits(parsed.items, "trial")
    assert report.valid, [issue.model_dump() for issue in report.issues]



def test_retired_ai_prompt_is_not_distributed():
    assert not list(ASSETS.rglob("AI整理提示词.txt"))
