"""Validate the frozen smoke client's wire payloads without starting inference."""
import hashlib

from app.server import CreateInput, JobInput, JobPreviewInput, ResumeInput
from app.parser import parse_text
from app.limits import evaluate_limits
from tools.smoke_release import SAMPLE, file_sha256, job_submission


PLAN = {"revision": "verified-preview-revision", "selected_count": 1,
        "generate_count": 3, "reusable_count": 1, "export_count": 4,
        "requires_confirmation": True}


def test_smoke_normal_and_resume_submissions_match_current_api():
    selected = {"item_ids": ["q0001"], "force": True}
    JobPreviewInput.model_validate(selected)
    endpoint, body = job_submission(PLAN, selected)
    job = JobInput.model_validate(body)
    assert endpoint == "jobs" and job.item_ids == ["q0001"] and job.force
    assert job.expected_revision == PLAN["revision"] and job.confirm_regeneration
    selection = JobPreviewInput.model_validate({"resume": True}).model_dump(exclude_defaults=True)
    endpoint, body = job_submission(PLAN, selection, resume=True)
    resumed = ResumeInput.model_validate(body)
    assert endpoint == "job/resume" and "resume" not in body
    assert resumed.expected_revision == PLAN["revision"] and resumed.confirm_regeneration


def test_smoke_example_is_current_auto_input_within_trial_limits():
    creation = CreateInput.model_validate({"name": "Original example", "text": SAMPLE})
    assert creation.settings is None
    parsed = parse_text(creation.text)
    assert parsed.valid and len(parsed.items) == 3
    assert sum(bool(item.answer) for item in parsed.items) == 1
    assert sum(len(item.cues) for item in parsed.items) == 4
    assert evaluate_limits(parsed.items, "trial", mode="auto").valid


def test_model_hash_check_streams_file_without_changing_bytes(tmp_path):
    path = tmp_path / "model.bin"
    payload = b"sample-check-block" * 100_000
    path.write_bytes(payload)
    assert file_sha256(path) == hashlib.sha256(payload).hexdigest()
    assert path.read_bytes() == payload
