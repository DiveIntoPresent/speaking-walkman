"""API boundary checks and signed-manifest verification for the open-source edition."""
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
import pytest

from app.licensing import LicenseError, b64encode, signature_message, verify_signed_document
from app.server import create_app

TOKEN = "local-unified-test-token-0123456789"
AUTH = {"X-App-Token": TOKEN}
MODEL = {"id": "test", "sha256": "abc", "voices_sha256": "def"}


def test_open_source_edition_exposes_full_capacity_and_removes_retired_endpoints(tmp_path, monkeypatch):
    app = create_app(tmp_path, TOKEN, model_config=MODEL, release_config={})
    monkeypatch.setattr(app.state.service, "_ensure_worker", lambda: None)
    with TestClient(app) as c:
        p = c.post("/api/projects", headers=AUTH, json={"text": "Q: Why?\nA: Yes.\n\n" * 4}).json()
        info = c.get("/api/info", headers=AUTH).json()
        assert info["edition"] == "full"
        assert info["distribution"]["mode"] == "free_open_source"
        assert "license" not in info
        assert c.post(f'/api/projects/{p["id"]}/jobs/preview', headers=AUTH, json={}).status_code == 200
        assert len(c.get(f'/api/projects/{p["id"]}', headers=AUTH).json()["suggested_ids"]) == 4
        assert c.get("/api/compute", headers=AUTH).status_code == 404
        assert c.get("/api/license", headers=AUTH).status_code == 404
        assert c.post("/api/license/activate", headers=AUTH, json={"code": "x"}).status_code == 404
        assert c.get("/api/status", headers=AUTH).json()["mode"] == "cpu"


def test_unconfigured_updates_and_sensitive_routes_require_local_auth(tmp_path):
    app = create_app(tmp_path, TOKEN, model_config=MODEL, release_config={})
    with TestClient(app) as c:
        assert c.post("/api/migration/preview", json={"source": "x"}).status_code == 403
        assert c.post("/api/updates/check", headers=AUTH).json()["configured"] is False
        assert c.put("/api/updates", headers=AUTH, json={"automatic": False}).json()["automatic"] is False
        assert c.put("/api/updates", headers=AUTH, json={"automatic": "false"}).status_code == 422
        assert c.get("/api/updates", headers={**AUTH, "Origin": "https://elsewhere.example"}).status_code == 403


def test_verify_signed_document_enforces_key_purpose_and_tamper_resistance():
    key = Ed25519PrivateKey.generate()
    pub = b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    trusted = {"ed25519-test": pub}
    payload = {
        "schema": 1, "purpose": "release", "product": "speaking-audio-maker",
        "major": 1, "version": "1.1.0",
    }
    doc = {
        "key_id": "ed25519-test",
        "payload": payload,
        "signature": b64encode(key.sign(signature_message(payload))),
    }
    assert verify_signed_document(doc, trusted, expected_purpose="release")["version"] == "1.1.0"
    with pytest.raises(LicenseError):
        verify_signed_document(doc, trusted, expected_purpose="other")
    with pytest.raises(LicenseError):
        verify_signed_document({**doc, "key_id": "unknown"}, trusted, expected_purpose="release")
    tampered = {**doc, "payload": {**payload, "version": "1.2.0"}}
    with pytest.raises(LicenseError):
        verify_signed_document(tampered, trusted, expected_purpose="release")
