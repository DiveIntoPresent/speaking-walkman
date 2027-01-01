"""Export choices, immutable resume settings and historical download authorization."""
from __future__ import annotations

import copy
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.domain import ExportOptions, GenerationSettings, QuestionItem, project_export_options
from app.engine import audio_settings, cache_key, model_signature, synthesis_signature
from app.paths import atomic_json
from app.server import create_app
from app.service import JobService, estimate_disk_space
from app.store import ProjectStore


CONFIG = {"id": "fake", "sha256": "model-hash", "voices_sha256": "voice-hash"}
TEXT = "Q: Where is your hometown?\nA: It is a quiet town.\n\nQ: Do you like it?\nA: Yes, very much."


def records_for(project):
    settings = GenerationSettings.model_validate(project["settings"])
    return {raw["id"]: {"id": raw["id"], "question": raw["question"], "cues": raw["cues"],
                        "answer": raw["answer"], "mode": "qa", "topic": raw["topic"], "part": raw["part"],
                        "duration_frames": 48000, "model_signature": model_signature(CONFIG),
                        "input_signature": synthesis_signature(QuestionItem.model_validate(raw), settings)}
            for raw in project["items"]}


@pytest.mark.parametrize("bad", [
    {"include_full": False, "include_segments": False},
    {"include_full": 1, "include_segments": False},
    {"include_full": "false", "include_segments": True},
    {"include_full": True, "other": True},
])
def test_export_options_reject_false_pair_coercion_and_extra_keys(bad):
    with pytest.raises(ValueError):
        ExportOptions.model_validate(bad)


def test_new_default_and_legacy_meanings_are_distinct(tmp_path):
    store = ProjectStore(tmp_path / "projects", "full")
    new = store.create("New", TEXT)
    assert new["export_options"] == {"include_full": False, "include_segments": True}
    old = copy.deepcopy(new)
    old.pop("export_options")
    assert project_export_options(old) == ExportOptions.legacy()
    store.save(old)
    assert store.load(old["id"])["export_options"] == {"include_full": True, "include_segments": False}


@pytest.mark.parametrize("unchanged_editor_fields", [False, True])
def test_export_only_save_keeps_interrupted_job_audio_and_synthesis_inputs(tmp_path, unchanged_editor_fields):
    store = ProjectStore(tmp_path / "projects", "trial")
    p = store.create("New", TEXT)
    p["records"] = records_for(p)
    p["job"] = {"id": "a" * 32, "status": "cancelled", "item_ids": list(p["records"]),
                "export_options": p["export_options"], "records": copy.deepcopy(p["records"])}
    store.save(p)
    item = QuestionItem.model_validate(p["items"][0])
    key = cache_key(item, GenerationSettings.model_validate(p["settings"]), CONFIG)
    revision = store.revision(p, CONFIG["sha256"])
    changes = {"export_options": {"include_full": True, "include_segments": True}}
    if unchanged_editor_fields:
        changes.update({key: copy.deepcopy(p[key]) for key in ("name", "text", "settings")})
    saved = store.update(p["id"], changes)
    assert saved["records"] == p["records"]
    assert saved["job"] == p["job"]
    assert key == cache_key(item, GenerationSettings.model_validate(saved["settings"]), CONFIG)
    assert audio_settings(p["settings"]) == audio_settings(saved["settings"])
    assert store.revision(saved, CONFIG["sha256"]) != revision


def test_resume_uses_original_choices_and_single_redo_uses_saved_choices(tmp_path, monkeypatch):
    store = ProjectStore(tmp_path / "projects", "trial")
    service = JobService(store, CONFIG)
    monkeypatch.setattr(service, "_ensure_worker", lambda: None)
    try:
        p = store.create("New", TEXT)
        first = service.start(p["id"])
        first_request = service.requests.get(timeout=1)
        saved = store.load(p["id"])
        saved["job"]["status"] = "cancelled"
        store.save(saved)
        service.active = None
        store.update(p["id"], {"export_options": {"include_full": True, "include_segments": True}})
        plan = service.preview(p["id"], resume=True)
        resumed = service.start(p["id"], resume=True, expected_revision=plan["revision"])
        request = service.requests.get(timeout=1)
        assert resumed["export_options"] == first["export_options"] == ExportOptions().model_dump()
        assert request["work_dirs"] == first_request["work_dirs"]
        saved = store.load(p["id"])
        saved["job"]["status"] = "cancelled"
        saved["records"] = records_for(saved)
        saved["last_export_item_ids"] = [raw["id"] for raw in saved["items"]]
        store.save(saved)
        service.active = None
        redo = service.start(p["id"], [saved["items"][0]["id"]], force=True)
        assert redo["export_options"] == {"include_full": True, "include_segments": True}
        assert redo["export_item_ids"] == saved["last_export_item_ids"]
    finally:
        service.close()


def publish_fixture(store, p, snapshot_items=None):
    exported_id = "b" * 32
    snapshot_items = copy.deepcopy(snapshot_items or p["items"])
    tracks = [{"id": row["id"], "question": row["question"], "cues": row["cues"], "answer": row["answer"], "mode": "qa"}
              for row in snapshot_items]
    manifest = {"export_id": exported_id, "mode": "auto", "total_seconds": 4, "files": ["index.html", "part.mp3", "part.lrc", "all.txt"],
                "tracks": tracks, "index": "index.html", "txt": "all.txt", "audio_parts": [
                    {"number": 1, "mp3": "part.mp3", "lrc": "part.lrc", "txt": "all.txt", "subtitle_characters": 100}],
                "export_options": ExportOptions().model_dump(),
                "source_snapshot": {"items": snapshot_items, "settings": p["settings"], "export_options": ExportOptions().model_dump()}}
    folder = store.directory(p["id"]) / "exports" / exported_id
    folder.mkdir(parents=True)
    (folder / "index.html").write_text("offline player", encoding="utf-8")
    (folder / "part.mp3").write_bytes(b"old-audio")
    (folder / "part.lrc").write_bytes(b"[00:00.00]Test\n")
    (folder / "all.txt").write_text("Transcript", encoding="utf-8")
    atomic_json(folder / "export.json", manifest)
    (folder.parent / (exported_id + ".zip")).write_bytes(b"old-zip")
    p["exports"] = manifest
    p["last_successful_export_id"] = exported_id
    store.save(p)
    return manifest


def test_parts_only_public_links_and_old_success_remain_after_edit(tmp_path):
    token = "export-options-backend-test-token"
    app = create_app(tmp_path, token, edition="trial", model_config=CONFIG)
    headers = {"X-App-Token": token}
    with TestClient(app) as client:
        store = app.state.store
        p = store.create("New", TEXT)
        manifest = publish_fixture(store, p)
        base = f'/api/projects/{p["id"]}'
        exposed = client.get(base, headers=headers).json()["exports"]
        assert "full_mp3_url" not in exposed and "lrc_url" not in exposed
        assert exposed["audio_parts"][0]["mp3_url"].endswith("/part.mp3")
        assert "source_snapshot" not in exposed
        edited = copy.deepcopy(p["items"])
        edited[0]["answer"] = "A different answer."
        store.update(p["id"], {"items": edited})
        exposed = client.get(base, headers=headers).json()["exports"]
        assert exposed["stale"] is True
        assert client.get(exposed["audio_parts"][0]["mp3_url"], headers=headers).content == b"old-audio"
        subtitle = client.get(exposed["audio_parts"][0]["lrc_url"], headers=headers)
        assert "part.lrc" in subtitle.headers["content-disposition"]
        assert subtitle.content == b"[00:00.00]Test\n"
        assert client.get(exposed["zip_url"], headers=headers).content == b"old-zip"
        denied = client.get(base + "/exports/" + "c" * 32 + "/files/part.mp3", headers=headers)
        assert denied.status_code == 404


def test_historical_download_uses_original_adjusted_quota_not_current_short_text(tmp_path):
    token = "export-options-quota-test-token-012345"
    app = create_app(tmp_path, token, edition="trial", model_config=CONFIG)
    with TestClient(app) as client:
        store = app.state.store
        p = store.create("New", TEXT)
        historical = copy.deepcopy(p["items"])
        historical[0]["pronunciations"] = {"quiet": "word " * 301}
        manifest = publish_fixture(store, p, historical)
        response = client.get(f'/api/projects/{p["id"]}/exports/{manifest["export_id"]}/files/part.mp3', headers={"X-App-Token": token})
        assert response.status_code == 400 and response.json()["valid"] is False


def test_api_rejects_empty_choice_and_options_do_not_multiply_trial_items(tmp_path):
    token = "export-options-input-test-token-012345"
    app = create_app(tmp_path, token, edition="trial", model_config=CONFIG)
    with TestClient(app) as client:
        headers = {"X-App-Token": token}
        p = client.post("/api/projects", headers=headers, json={"name": "Test", "text": TEXT}).json()
        base = f'/api/projects/{p["id"]}'
        assert client.put(base, headers=headers, json={"export_options": {"include_full": False, "include_segments": False}}).status_code == 422
        assert client.put(base, headers=headers, json={"export_options": {"include_full": True, "include_segments": True}}).status_code == 200
        preview = client.post(base + "/jobs/preview", headers=headers, json={"item_ids": [row["id"] for row in p["items"]]})
        assert preview.status_code == 200 and preview.json()["export_count"] == 2
        assert preview.json()["export_options"] == {"include_full": True, "include_segments": True}


def test_disk_estimate_counts_each_requested_layout_once():
    item = QuestionItem(id="q", question="Where?", answer="A quiet town.")
    settings = GenerationSettings()
    full = estimate_disk_space([item], settings, ExportOptions.legacy())
    parts = estimate_disk_space([item], settings, ExportOptions())
    both = estimate_disk_space([item], settings, ExportOptions(include_full=True, include_segments=True))
    assert full["compilation_mp3_bytes"] == parts["compilation_mp3_bytes"]
    assert both["compilation_mp3_bytes"] == 2 * full["compilation_mp3_bytes"]
    assert both["speech_pcm_bytes"] == full["speech_pcm_bytes"]


def test_reused_export_does_not_train_cold_encoder_timing(tmp_path):
    from app.estimation import JobEstimate, TimingHistory
    history = TimingHistory(tmp_path / "history.json", "fixture")
    estimate = JobEstimate({}, history)
    estimate.export_begin(24000, 0, 100, segment_frames=24000)
    estimate.export_progress("export_segments", 0, 48000)
    estimate.export_progress("export_segments", 24000, 48000, cache_reused=True)
    estimate.export_progress("export_segments", 48000, 48000, cache_reused=True)
    assert "export_segments" not in history.values
    assert "export_segments" in estimate.completed_phases


def test_many_export_progress_updates_use_few_durable_project_saves(tmp_path, monkeypatch):
    store = ProjectStore(tmp_path / "projects", "trial")
    service = JobService(store, CONFIG)
    monkeypatch.setattr(service, "_ensure_worker", lambda: None)
    try:
        p = store.create("New", TEXT)
        p["records"] = records_for(p)
        store.save(p)
        job = service.start(p["id"])
        saved = store.load(p["id"])
        saved["job"].update(status="exporting", records=saved["records"])
        store.save(saved)
        saves = []
        original_save = store.save
        def counted_save(value):
            saves.append(value["job"].get("export_progress"))
            return original_save(value)
        monkeypatch.setattr(store, "save", counted_save)
        def exporting(folder, name, records, check_cancel=None, progress=None, **options):
            folder.mkdir(parents=True)
            (folder / "index.html").write_text("test", encoding="utf-8")
            for number in range(1001):
                progress({"stage": "export_segments", "done": number, "total": 1000})
            return {"index": "index.html", "files": ["index.html"], "tracks": [], "total_seconds": 4}
        monkeypatch.setattr("app.exporter.export_project", exporting)
        service._export_safe(p["id"], job["id"])
        assert store.load(p["id"])["job"]["status"] == "completed"
        assert len(saves) < 12
        assert any(value and value.get("done") == 1000 for value in saves)
    finally:
        service.close()

