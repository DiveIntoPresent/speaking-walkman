"""Current speech rules, legacy artifacts and preview text share safe contracts."""
from __future__ import annotations

import copy

from fastapi.testclient import TestClient
import pytest

from app.domain import GenerationSettings, QuestionItem
from app.engine import model_signature, record_matches, synthesis_signature
from app.limits import evaluate_limits
from app.server import create_app
from app.service import JobService, estimate_disk_space
from app.spoken_text import LEGACY_SPOKEN_TEXT_VERSION, SPOKEN_TEXT_VERSION
from app.store import ProjectStore


CONFIG = {"id": "speech-rules", "sha256": "model-test", "voices_sha256": "voice-test"}


def legacy_record(raw, settings):
    item = QuestionItem.model_validate(raw)
    return {"id": item.id, "question": item.question, "cues": item.cues, "answer": item.answer,
            "mode": "qa", "topic": item.topic, "part": item.part, "duration_frames": 48000,
            "response_wait_frames": 0, "model_signature": model_signature(CONFIG),
            "input_signature": synthesis_signature(item, settings, spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION)}


def historical_snapshot(project, *, version=None):
    items = copy.deepcopy(project["items"])
    snapshot = {"items": items, "settings": project["settings"], "export_options": project["export_options"]}
    if version is not None:
        snapshot["spoken_text_version"] = version
    return {"export_id": "a" * 32, "mode": "auto", "source_snapshot": snapshot,
            "export_options": project["export_options"],
            "tracks": [{"id": row["id"], "question": row["question"], "answer": row["answer"],
                        "cues": row["cues"], "mode": "qa"} for row in items]}


@pytest.fixture
def service(tmp_path, monkeypatch):
    store = ProjectStore(tmp_path / "projects", "trial")
    service = JobService(store, CONFIG)
    monkeypatch.setattr(service, "_ensure_worker", lambda: None)
    try:
        yield store, service
    finally:
        service.close()


def test_old_600_word_export_keeps_legacy_quota_but_current_job_is_601(service):
    store, service = service
    p = store.create("Legacy", "Q: him/her\nA: " + "word " * 298 + "\n\nQ: Why?\nA: " + "word " * 299)
    items = [QuestionItem.model_validate(raw) for raw in p["items"]]
    assert evaluate_limits(items, "trial", spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION).totals.adjusted.total_words == 600
    current = evaluate_limits(items, "trial")
    assert current.totals.adjusted.total_words == 601 and not current.valid
    p["exports"] = historical_snapshot(p)
    assert service.published_export(p) == p["exports"]
    p["exports"]["source_snapshot"]["spoken_text_version"] = SPOKEN_TEXT_VERSION
    with pytest.raises(ValueError):
        service.published_export(p)


def test_existing_affected_wav_is_playable_without_being_current_reusable(service):
    store, service = service
    p = store.create("Legacy", "Q: Did you meet him/her?\nA: Yes.")
    settings = GenerationSettings.model_validate(p["settings"])
    raw = p["items"][0]
    record = legacy_record(raw, settings)
    p["records"] = {raw["id"]: record}
    assert not record_matches(record, QuestionItem.model_validate(raw), settings)
    assert service.validate_audio_record(p, raw["id"]) is record
    p["exports"] = historical_snapshot(p)
    assert service.export_is_stale(p, p["exports"])
    ordinary = store.create("Unchanged", "Q: Why?\nA: Because it helps.")
    ordinary["exports"] = historical_snapshot(ordinary)
    assert not service.export_is_stale(ordinary, ordinary["exports"])


def test_current_profile_snapshot_uses_expanded_quota_and_unknown_profile_rejects(service):
    store, service = service
    p = store.create("Current", "Q: him/her\nA: Yes.")
    p["exports"] = historical_snapshot(p, version=SPOKEN_TEXT_VERSION)
    assert service.published_export(p) == p["exports"]
    p["exports"]["source_snapshot"]["spoken_text_version"] = "unsupported-future-format"
    with pytest.raises(ValueError):
        service.published_export(p)


@pytest.mark.parametrize("variant,expected", [("original", "him or her"), ("adjusted", "him/her")])
def test_short_preview_expands_original_once_and_keeps_explicit_replacement_final(service, variant, expected):
    store, service = service
    p = store.create("Current", "Q: Did you meet him/her?\nA: Yes.")
    item = p["items"][0]
    service.start_pronunciation_preview(p["id"], item["id"], item, "him/her", "him/her", variant,
                                        "answer", p["settings"], "draft-1")
    request = service.requests.get(timeout=1)
    assert request["text"] == expected
    assert request["text_preprocessed"] is True
    assert request["spoken_text_version"] == SPOKEN_TEXT_VERSION
    assert store.load(p["id"])["items"] == p["items"]


def test_expanded_preview_limits_are_rechecked_after_automatic_or(service):
    store, service = service
    source = " ".join(["him/her"] * 7)
    p = store.create("Current", "Q: " + source + "?\nA: Yes.")
    item = p["items"][0]
    with pytest.raises(ValueError, match="实际试听"):
        service.start_pronunciation_preview(p["id"], item["id"], item, source, "Custom", "original",
                                            "answer", p["settings"], "draft-1")
    assert not service.is_busy


def test_preflight_reports_only_affected_reading_updates_without_model_upgrade(service, monkeypatch):
    store, service = service
    p = store.create("Mixed", "Q: Did you meet him/her?\nA: Yes.\n\nQ: Why?\nA: It helps.")
    settings = GenerationSettings.model_validate(p["settings"])
    p["records"] = {raw["id"]: legacy_record(raw, settings) for raw in p["items"]}
    store.save(p)
    monkeypatch.setattr("app.engine.read_speech_cache", lambda path, item, settings, *args, **kwargs:
                        p["records"][item.id] if record_matches(p["records"][item.id], item, settings) else None)
    plan = service.preview(p["id"])
    assert plan["generate_count"] == plan["spoken_text_changed_count"] == 1
    assert plan["reusable_count"] == 1 and plan["model_upgrade"] is False
    assert plan["spoken_text_upgrade"] is True and "读音规则已更新" in plan["reason"]


def test_unselected_legacy_affected_record_is_kept_when_another_item_starts(service):
    store, service = service
    p = store.create("Mixed", "Q: Did you meet him/her?\nA: Yes.\n\nQ: Why?\nA: It helps.")
    settings = GenerationSettings.model_validate(p["settings"])
    p["records"] = {raw["id"]: legacy_record(raw, settings) for raw in p["items"]}
    original = copy.deepcopy(p["records"][p["items"][0]["id"]])
    store.save(p)
    job = service.start(p["id"], [p["items"][1]["id"]])
    saved = store.load(p["id"])
    assert saved["records"][p["items"][0]["id"]] == original
    assert job["spoken_text_version"] == SPOKEN_TEXT_VERSION


def test_disk_estimate_uses_spoken_expansion():
    settings = GenerationSettings()
    item = QuestionItem(id="q", question="him/her", answer="Yes.")
    expanded = QuestionItem(id="q", question="him or her", answer="Yes.")
    assert estimate_disk_space([item], settings) == estimate_disk_space([expanded], settings)


def test_old_affected_audio_route_stays_playable_but_public_flags_request_update(tmp_path):
    token = "spoken-history-api-0123456789abcdef"
    app = create_app(tmp_path, token=token, edition="trial", model_config=CONFIG)
    with TestClient(app) as client:
        store = app.state.store
        p = store.create("Legacy", "Q: Did you meet him/her?\nA: Yes.")
        raw = p["items"][0]
        settings = GenerationSettings.model_validate(p["settings"])
        record = legacy_record(raw, settings)
        source = store.directory(p["id"]) / "cache/example.wav"
        source.parent.mkdir()
        source.write_bytes(b"RIFF-a-legacy-record")
        record["track_path"] = str(source)
        p["records"] = {raw["id"]: record}
        store.save(p)
        response = client.get(f'/api/projects/{p["id"]}', headers={"X-App-Token": token})
        flags = response.json()["records"][raw["id"]]
        assert flags["matches_current"] is False and flags["reusable_for_generation"] is False
        assert client.get(flags["audio_url"], headers={"X-App-Token": token}).content == source.read_bytes()
