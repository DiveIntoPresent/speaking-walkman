"""Public help assets must remain identical in the UI, downloads and package."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.limits import evaluate_limits
from app.parser import parse_text
from app.server import create_app


ROOT = Path(__file__).resolve().parents[1]
TOKEN = "help-assets-local-token-0123456789"
AUTH = {"X-App-Token": TOKEN}
CONFIG = {"id": "test-model", "sha256": "test-signature", "voices_sha256": "test-voices"}


@pytest.fixture
def client(tmp_path):
    app = create_app(data_dir=tmp_path, token=TOKEN, edition="trial", model_config=CONFIG)
    with TestClient(app) as connection:
        yield connection


def test_help_assets_require_header_token_and_reject_cross_origin(client):
    assert client.get("/api/help-assets").status_code == 403
    assert client.get("/api/help-assets?token=" + TOKEN).status_code == 403
    assert client.get("/api/help-assets", headers={"X-App-Token": "wrong"}).status_code == 403
    assert client.get("/api/help-assets", headers={**AUTH, "Origin": "https://external.example"}).status_code == 403
    assert client.get("/api/help-assets", headers={**AUTH, "Host": "external.example"}).status_code == 403


def test_help_assets_are_exactly_the_shipped_utf8_sources(client):
    response = client.get("/api/help-assets", headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "example": (ROOT / "assets" / "templates" / "口语问答模板.txt").read_text(encoding="utf-8"),
    }


def test_shared_three_question_example_covers_every_part_and_fits_trial(client):
    payload = client.get("/api/help-assets", headers=AUTH).json()
    parsed = parse_text(payload["example"])
    assert parsed.valid, parsed.issues
    assert [item.part for item in parsed.items] == [1, 2, 3]
    assert len(parsed.items[1].cues) == 4
    assert evaluate_limits(parsed.items, "trial").valid
    preview = client.post("/api/preview", headers=AUTH, json={"text": payload["example"]})
    assert preview.status_code == 200
    assert preview.json()["valid"]


def test_ai_prompt_removed_without_breaking_the_example(client):
    payload = client.get("/api/help-assets", headers=AUTH).json()
    assert set(payload) == {"example"}
    assert not (ROOT / "assets" / "AI整理提示词.txt").exists()


def test_public_help_assets_do_not_include_personal_bank_or_recordings(client):
    payload = client.get("/api/help-assets", headers=AUTH).json()
    combined = payload["example"]
    for private_name in ("2026年9-12月雅思口语题库", "xwechat_files", "wxid_"):
        assert private_name not in combined
    # Check address-shaped text without storing a real private address here.
    import re
    assert not re.search(r"[\u4e00-\u9fff]{2,}(?:路|街)\s*\d+号", combined)
    assert len(parse_text(payload["example"]).items) == 3
