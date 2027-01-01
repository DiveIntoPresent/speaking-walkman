"""Public bundled bank integrity and TXT-only HTTP contract (no personal input)."""
from collections import Counter
import hashlib
import json
from pathlib import Path
from urllib.parse import unquote

from fastapi.testclient import TestClient
import pytest

from app.parser import parse_text
from app.server import create_app

TOKEN = "bank-test-local-token-0123456789"
AUTH = {"X-App-Token": TOKEN}
ROOT = Path(__file__).resolve().parents[1]
CATALOG = json.loads((ROOT / "assets/banks/manifest.json").read_text("utf-8"))


def test_bundled_bank_fields_and_file_hashes_match():
    banks = []
    for entry in CATALOG["banks"]:
        payload = (ROOT / "assets/banks" / entry["filename"]).read_bytes()
        assert len(payload) == entry["bytes"]
        assert hashlib.sha256(payload).hexdigest() == entry["sha256"]
        text = payload.decode("utf-8-sig")
        result = parse_text(text)
        assert not result.issues, result.issues
        assert len(result.items) == 588
        assert Counter(i.part for i in result.items) == {1: 209, 2: 55, 3: 324}
        assert len({i.topic for i in result.items}) == 88
        assert sum(len(i.cues) for i in result.items) == 225
        assert sum(line.startswith("A:") for line in text.splitlines()) == 588
        assert all(bool(i.answer) == (entry["mode"] == "qa") for i in result.items)
        banks.append(result.items)
    assert [i.model_dump(exclude={"answer", "source_lines"}) for i in banks[0]] == [
        i.model_dump(exclude={"answer", "source_lines"}) for i in banks[1]]


def test_revised_reference_bank_names_keep_stable_ids_and_download_contract():
    expected = [
        ("ielts-2026-09-12-qa", "参考题库（问答版）",
         "雅思口语参考题库-2026年9-12月-问答版.txt",
         "51d390842d27e5245cbbf93fc2bfe049d149fe7be602ece0002f004f56714184"),
        ("ielts-2026-09-12-questions", "参考题库（纯问题版）",
         "雅思口语参考题库-2026年9-12月-纯问题版.txt",
         "0f08b36fc1805b81fee63a45e9b1d8519aa695725d3c191d37e8c6c6a6915d52"),
    ]
    for entry, (sid, title, filename, revised_sha) in zip(CATALOG["banks"], expected):
        assert entry["id"] == sid and entry["title"].endswith(title)
        assert "2026年9" in entry["title"] and "12月" in entry["title"]
        assert entry["filename"] == filename and entry["sha256"] == revised_sha
        assert entry["download_url"] == f"/api/banks/{sid}"


@pytest.mark.parametrize("edition", ["trial", "full"])
def test_banks_complete_download_and_draft_storage_in_both_editions(tmp_path, edition, monkeypatch):
    app = create_app(tmp_path, TOKEN, edition, model_config={"id": "test", "sha256": "test-model", "voices_sha256": "test-voices"})
    monkeypatch.setattr(app.state.service, "_ensure_worker", lambda: None)
    with TestClient(app) as client:
        assert client.get("/api/banks").status_code == 403
        assert client.get("/api/banks/ielts-2026-09-12-qa?token=" + TOKEN).status_code == 403
        catalog = client.get("/api/banks", headers=AUTH).json()
        assert catalog == CATALOG
        for entry in catalog["banks"]:
            download = client.get(entry["download_url"], headers=AUTH)
            assert download.status_code == 200
            assert entry["filename"] in unquote(download.headers["content-disposition"])
            assert hashlib.sha256(download.content).hexdigest() == entry["sha256"]
            text = download.content.decode("utf-8-sig")
            preview = client.post("/api/preview", headers=AUTH, json={"text": text, "mode": entry["mode"]})
            assert preview.status_code == 200 and preview.json()["valid"]
            assert len(preview.json()["items"]) == 588
            assert len(preview.json()["suggested_ids"]) == (3 if edition == "trial" else 588)
            project = client.post("/api/projects", headers=AUTH, json={
                "name": entry["title"], "text": text, "settings": {"mode": entry["mode"]}})
            assert project.status_code == 200, project.text
            saved = project.json()
            assert len(saved["items"]) == 588 and saved["settings"]["mode"] == "auto"
            assert saved["pending_answer_count"] == (588 if entry["mode"] == "questions" else 0)
            if edition == "trial":
                rejected = client.post(f'/api/projects/{saved["id"]}/jobs', headers=AUTH,
                                       json={"item_ids": [i["id"] for i in saved["items"][:4]]})
                assert rejected.status_code == 400 and app.state.service.active is None
        assert client.get("/api/banks/not-a-bank", headers=AUTH).status_code == 404
        for route in ("/api/imports", "/api/import-profiles"):
            assert client.get(route, headers=AUTH).status_code == 404
            assert client.post(route, headers=AUTH, json={}).status_code == 404
        assert client.get("/static/import-wizard.js").status_code == 404


def test_question_drafts_and_selected_ready_answers_are_independent(tmp_path, monkeypatch):
    app = create_app(tmp_path, TOKEN, "trial", model_config={"id": "test", "sha256": "test-model", "voices_sha256": "test-voices"})
    monkeypatch.setattr(app.state.service, "_ensure_worker", lambda: None)
    with TestClient(app) as client:
        body = "Q: First question?\nA:\n\nQ: Second question?\nA: A complete answer.\n"
        preview = client.post("/api/preview", headers=AUTH, json={"text": body}).json()
        assert preview["valid"] and not preview["issues"] and not preview["repair_contexts"]
        assert preview["pending_answer_ids"] == ["q0001"]
        project = client.post("/api/projects", headers=AUTH, json={"text": body}).json()
        pid = project["id"]
        accepted = client.post(f"/api/projects/{pid}/jobs", headers=AUTH,
                               json={"item_ids": ["q0001", "q0002"]})
        assert accepted.status_code == 200, accepted.text


def test_legacy_client_create_mode_cannot_override_automatic_recording(tmp_path):
    app = create_app(tmp_path, TOKEN, "trial", model_config={"id": "test"})
    with TestClient(app) as client:
        project = client.post("/api/projects", headers=AUTH,
            json={"text": "Q: Ready?\nA:\n", "mode": "questions"}).json()
        assert project["settings"]["mode"] == "auto"
        assert project["ready_ids"] == ["q0001"]


def test_october_23_language_revision_and_source_free_txt():
    assert CATALOG["source_version"] == "2026.10.23"
    assert all(entry["version"] == "2026.10.23" for entry in CATALOG["banks"])
    text = (ROOT / "assets/banks" / CATALOG["banks"][0]["filename"]).read_text("utf-8-sig")
    items = {item.id: item for item in parse_text(text).items}
    assert items["q0017"].question == "Were there any kinds of fruit or vegetables you disliked as a child?"
    assert items["q0185"].question == "What makes you feel comfortable at home?"
    assert items["q0238"].cues[-1] == "And explain why you don’t like it"
    assert "traffic moves more slowly" in items["q0394"].answer
    assert "She practises for a short time every day" in items["q0469"].answer
    assert "bring a product to our attention" in items["q0555"].answer
    assert "qualify for a discount" in items["q0555"].answer
    assert "The market was held in a public square." in items["q0402"].answer
    assert "choose a reminder date before each renewal" in items["q0544"].answer
    assert "already consumer protections" in items["q0544"].answer
    assert "one page" in items["q0544"].answer and "cancel" in items["q0544"].answer
    assert "校订说明" not in text and "记忆提示" not in text and "替换提示" not in text
    assert "Were there any kind of fruits and vegetables" not in text
