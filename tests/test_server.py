"""Exercise the real local HTTP boundary without loading a model session."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient
import pytest

from app.server import create_app


TOKEN = "local-test-token-0123456789abcdef"
AUTH = {"X-App-Token": TOKEN}
SIMPLE = "Topic: Home\nPart: 1\n\nQ: Where do you live?\nA: I live in Shanghai.\n"
CONFIG = {"id": "test-model", "sha256": "test-signature", "voices_sha256": "test-voices"}


@pytest.fixture
def local_app(tmp_path, monkeypatch):
    app = create_app(data_dir=tmp_path, token=TOKEN, edition="trial", model_config=CONFIG)
    # A valid start still executes real validation/cache/job persistence; no child
    # process or model download is needed to exercise those entry points.
    monkeypatch.setattr(app.state.service, "_ensure_worker", lambda: None)
    with TestClient(app) as client:
        yield app, client


def create(client, text=SIMPLE):
    response = client.post("/api/projects", headers=AUTH, json={"name": "口语练习", "text": text})
    assert response.status_code == 200, response.text
    return response.json()


def test_api_requires_header_token_and_does_not_accept_query_for_json(local_app):
    _, client = local_app
    assert client.get("/api/info").status_code == 403
    assert client.get("/api/info?token=" + TOKEN).status_code == 403
    assert client.get("/api/info", headers={"X-App-Token": "bad"}).status_code == 403
    response = client.get("/api/info", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["edition"] == "trial"
    assert response.json()["cpu_only"] is True
    assert response.json()["runtime"]["mode"] == "cpu"


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example"},
    {"Origin": "http://evil.example"},
    {"Origin": "http://testserver:9999"},
    {"Host": "evil.example"},
    {"Host": "127.0.0.1.evil.example"},
])
def test_other_sites_and_nonlocal_hosts_are_rejected(local_app, headers):
    _, client = local_app
    assert client.get("/api/info", headers={**AUTH, **headers}).status_code == 403


def test_same_origin_and_security_response_headers(local_app):
    _, client = local_app
    response = client.get("/api/info", headers={**AUTH, "Origin": "http://testserver"})
    assert response.status_code == 200
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_preview_create_update_and_item_edit_serialization(local_app):
    app, client = local_app
    preview = client.post("/api/preview", headers=AUTH, json={"text": SIMPLE}).json()
    assert preview["valid"] and len(preview["items"]) == 1
    p = create(client)
    assert p["items"][0]["question"] == "Where do you live?"
    changed = p["items"][0] | {"answer": "I live near a quiet lake.", "pronunciations": {"lake": "layk"}}
    response = client.put(f'/api/projects/{p["id"]}', headers=AUTH, json={"items": [changed]})
    assert response.status_code == 200, response.text
    saved = response.json()
    assert "I live near a quiet lake." in saved["text"]
    assert saved["items"][0]["pronunciations"] == {"lake": "layk"}
    assert saved["job"]["status"] == "idle"
    assert app.state.store.load(p["id"])["text"] == saved["text"]
    assert client.get("/api/projects", headers=AUTH).json()["projects"][0]["item_count"] == 1


def test_trial_allows_large_drafts_but_enforces_selected_spoken_content(local_app):
    _, client = local_app
    four = "\n".join(["Q: Why?\nA: Yes.\n"] * 4)
    preview = client.post("/api/preview", headers=AUTH, json={"text": four})
    assert preview.status_code == 200 and preview.json()["valid"]
    four_project = create(client, four)
    assert len(four_project["items"]) == 4
    assert client.post(f'/api/projects/{four_project["id"]}/jobs', headers=AUTH, json={}).status_code == 400
    p = create(client)
    changed = p["items"][0] | {"answer": " ".join(["word"] * 301)}
    response = client.put(f'/api/projects/{p["id"]}', headers=AUTH, json={"items": [changed]})
    assert response.status_code == 200
    rejected = client.post(f'/api/projects/{p["id"]}/jobs', headers=AUTH, json={})
    assert rejected.status_code == 400
    assert any("301" in i["message"] for i in rejected.json()["issues"])
    assert client.get(f'/api/projects/{p["id"]}', headers=AUTH).json()["items"][0]["answer"] == changed["answer"]


def test_trial_exact_total_and_overflow(local_app):
    _, client = local_app
    q, a = " ".join(["word"] * 100), " ".join(["word"] * 200)
    exact = f"Q: {q}\nA: {a}\n\nQ: {q}\nA: {a}\n"
    result = client.post("/api/preview", headers=AUTH, json={"text": exact}).json()
    assert result["valid"]
    assert len(result["suggested_ids"]) == 2
    p = create(client, exact + " extra")
    response = client.post(f'/api/projects/{p["id"]}/jobs', headers=AUTH, json={})
    assert response.status_code == 400
    assert any("601" in i["message"] for i in response.json()["issues"])


def test_pronunciation_expansion_cannot_bypass_trial_quota(local_app):
    _, client = local_app
    p = create(client)
    altered = p["items"][0] | {"pronunciations": {"Shanghai": " ".join(["word"] * 301)}}
    response = client.put(f'/api/projects/{p["id"]}', headers=AUTH, json={"items": [altered]})
    assert response.status_code == 200
    rejected = client.post(f'/api/projects/{p["id"]}/jobs', headers=AUTH, json={})
    assert rejected.status_code == 400
    assert any("读音调整后" in i["message"] for i in rejected.json()["issues"])


@pytest.mark.parametrize("resume", [False, True])
def test_job_and_resume_revalidate_forged_saved_project(local_app, resume):
    app, client = local_app
    p = create(client)
    forged = app.state.store.load(p["id"])
    forged["items"][0]["answer"] = " ".join(["word"] * 301)
    forged["job"] = {"status": "interrupted", "item_ids": [forged["items"][0]["id"]]}
    app.state.store.save(forged)
    endpoint = "job/resume" if resume else "jobs"
    response = client.post(f'/api/projects/{p["id"]}/{endpoint}', headers=AUTH,
                           **({} if resume else {"json": {"item_ids": [p["items"][0]["id"]]}}))
    assert response.status_code == 400
    assert app.state.service.active is None
    assert any("301" in i["message"] for i in response.json()["issues"])


def test_valid_job_checks_item_ids_and_rejects_parallel_mutation(local_app):
    app, client = local_app
    p = create(client)
    path = f'/api/projects/{p["id"]}'
    empty = client.post(path + "/jobs", headers=AUTH, json={"item_ids": []})
    assert empty.status_code == 400
    assert "至少选择" in empty.json()["detail"]
    assert app.state.service.active is None
    assert client.post(path + "/jobs", headers=AUTH, json={"item_ids": ["unknown"]}).status_code == 400
    ids = [p["items"][0]["id"]]
    assert client.post(path + "/jobs", headers=AUTH, json={"item_ids": ids * 2}).status_code == 400
    response = client.post(path + "/jobs", headers=AUTH, json={"item_ids": ids})
    assert response.status_code == 200 and response.json()["status"] == "queued"
    assert client.put(path, headers=AUTH, json={"name": "edit while running"}).status_code == 409
    assert client.post(path + "/jobs", headers=AUTH, json={"item_ids": ids}).status_code == 400
    assert client.post(path + "/job/cancel", headers=AUTH).json()["status"] == "cancelling"
    assert app.state.service.cancel_event.is_set()


def test_client_cannot_select_edition_or_invalid_settings(local_app):
    _, client = local_app
    assert client.post("/api/projects", headers=AUTH, json={"text": SIMPLE, "edition": "full"}).status_code == 422
    p = create(client)
    endpoint = f'/api/projects/{p["id"]}'
    assert client.put(endpoint, headers=AUTH, json={"edition": "full"}).status_code == 422
    assert client.put(endpoint, headers=AUTH, json={"settings": {"speed": 20}}).status_code in {400, 422}
    assert client.put(endpoint, headers=AUTH, json={"settings": {"answer_voice": "unknown"}}).status_code in {400, 422}
    assert client.get("/api/info", headers=AUTH).json()["edition"] == "trial"


def test_file_routes_never_read_outside_project_export_or_cache(local_app, tmp_path):
    app, client = local_app
    p = create(client)
    secret = tmp_path / "private.txt"
    secret.write_text("PRIVATE-SENTINEL", encoding="utf-8")
    stored = app.state.store.load(p["id"])
    stored["exports"] = {"export_id": "export1", "files": ["../private.txt"]}
    stored["records"] = {"bad": {"track_path": str(secret)}}
    app.state.store.save(stored)
    for path in [f'/api/projects/{p["id"]}/files/%2e%2e/private.txt',
                 f'/api/projects/{p["id"]}/files/not-listed.txt',
                 f'/api/projects/{p["id"]}/audio/bad']:
        response = client.get(path, headers=AUTH)
        assert response.status_code in {400, 404}
        assert "PRIVATE-SENTINEL" not in response.text


def test_media_query_token_is_allowed_but_required(local_app):
    _, client = local_app
    p = create(client)
    path = f'/api/projects/{p["id"]}/audio/not-generated'
    assert client.get(path).status_code == 403
    # Authentication passes, then a missing file produces 404.
    assert client.get(path + "?token=" + TOKEN).status_code == 404


def test_diagnostics_do_not_include_source_text_paths_or_task_errors(local_app, tmp_path):
    app, client = local_app
    p = create(client, "Q: What is your private word?\nA: PRIVATE-SENTINEL.\n")
    stored = app.state.store.load(p["id"])
    stored["job"]["error"] = "PRIVATE-ERROR " + str(tmp_path)
    app.state.store.save(stored)
    response = client.get("/api/diagnostics", headers=AUTH)
    assert response.status_code == 200
    encoded = json.dumps(response.json(), ensure_ascii=False)
    assert "PRIVATE" not in encoded and str(tmp_path) not in encoded
    assert response.json()["project_count"] == 1


def test_invalid_application_edition_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="版本"):
        create_app(data_dir=tmp_path, token=TOKEN, edition="unlimited", model_config=CONFIG)


def test_invalid_launch_token_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="令牌"):
        create_app(data_dir=tmp_path, token="short", edition="trial", model_config=CONFIG)
