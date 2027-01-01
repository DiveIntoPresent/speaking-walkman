"""Automatic content, grouped question-only notices and legacy API guards."""
from fastapi.testclient import TestClient
import pytest

from app.server import create_app

TOKEN = "automatic-recording-local-token-0123456789"
AUTH = {"X-App-Token": TOKEN}
CONFIG = {"id": "test", "sha256": "test-model", "voices_sha256": "test-voices"}
MIXED = "Topic: Home\nPart: 1\nQ: First question?\nA: A complete answer.\n\nQ: Second question?\nA: \n\nTopic: Travel\nPart: 2\nQ: Describe a short journey.\nCues:\n- Where you went\n- Who went with you\n"


@pytest.fixture
def connection(tmp_path, monkeypatch):
    app = create_app(tmp_path, TOKEN, "trial", model_config=CONFIG)
    monkeypatch.setattr(app.state.service, "_ensure_worker", lambda: None)
    with TestClient(app) as client:
        yield app, client


def test_preview_groups_empty_and_missing_answers_without_format_errors(connection):
    _, client = connection
    preview = client.post("/api/preview", headers=AUTH,
        json={"text": MIXED, "mode": "qa"}).json()
    assert preview["valid"] and not preview["issues"] and not preview["repair_contexts"]
    assert preview["qa_count"] == 1 and preview["question_only_count"] == 2
    assert preview["question_only_summary"]["count"] == 2
    assert [i["id"] for i in preview["question_only_summary"]["items"]] == ["q0002", "q0003"]
    assert [i["line"] for i in preview["question_only_summary"]["items"]] == [6, 11]
    assert preview["ready_ids"] == preview["suggested_ids"] == ["q0001", "q0002", "q0003"]


def test_mixed_project_keeps_raw_text_and_creates_one_automatic_task(connection):
    _, client = connection
    text = MIXED.replace("\n", "\r\n")
    response = client.post("/api/projects", headers=AUTH, json={"text": text})
    assert response.status_code == 200, response.text
    p = response.json()
    assert p["text"] == text and p["settings"]["mode"] == "auto"
    assert p["qa_count"] == 1 and p["question_only_count"] == 2
    result = client.post(f'/api/projects/{p["id"]}/jobs', headers=AUTH, json={})
    assert result.status_code == 200, result.text
    assert result.json()["mode"] == "auto"


@pytest.mark.parametrize("legacy", ["qa", "questions"])
def test_legacy_mode_on_requests_cannot_suppress_answers_or_bypass_quota(connection, legacy):
    app, client = connection
    body = "Q: Why?\nA: " + "word " * 301
    p = client.post("/api/projects", headers=AUTH,
        json={"text": body, "mode": legacy, "settings": {"mode": legacy}}).json()
    assert p["settings"]["mode"] == "auto"
    result = client.post(f'/api/projects/{p["id"]}/jobs', headers=AUTH, json={})
    assert result.status_code == 400 and app.state.service.active is None
    assert any("301" in issue["message"] for issue in result.json()["issues"])


@pytest.mark.parametrize("operation", ["jobs", "job/resume"])
def test_forged_saved_legacy_mode_cannot_bypass_automatic_spoken_limits(connection, operation):
    app, client = connection
    p = client.post("/api/projects", headers=AUTH,
        json={"text": "Q: Why?\nA: " + "word " * 301}).json()
    stored = app.state.store.load(p["id"])
    stored["settings"]["mode"] = "questions"
    stored["job"] = {"status": "interrupted", "mode": "questions", "item_ids": ["q0001"]}
    app.state.store.save(stored)
    response = client.post(f'/api/projects/{p["id"]}/{operation}', headers=AUTH,
        **({"json": {"item_ids": ["q0001"], "force": True}} if operation == "jobs" else {}))
    assert response.status_code == 400
    assert app.state.service.active is None
    assert any("301" in issue["message"] for issue in response.json()["issues"])


def test_missing_question_still_requires_exact_source_repair(connection):
    _, client = connection
    text = "Topic: Home\nA: Orphan answer.\n\nQ:\nA: Another answer.\n"
    result = client.post("/api/preview", headers=AUTH, json={"text": text}).json()
    assert not result["valid"] and result["repair_contexts"]
    assert any("Q:" in issue["message"] or "问题" in issue["message"] for issue in result["issues"])
    assert client.post("/api/projects", headers=AUTH, json={"text": text}).status_code == 400

