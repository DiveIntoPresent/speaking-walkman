"""State and race regressions with no TTS session or external resources."""

from __future__ import annotations

from pathlib import Path
import threading
import time

from fastapi.testclient import TestClient
import pytest

from app.server import create_app
from app.domain import GenerationSettings, QuestionItem, effective_settings, unanswered_wait_seconds
from app.engine import model_signature, synthesis_signature, render_signature, RATE
from app.service import JobService, estimate_disk_space
from app.store import InvalidContent, ProjectStore


CONFIG = {"id": "fake", "sha256": "model-hash", "voices_sha256": "voice-hash"}
TEXT = "\n".join(f"Q: Question {i}?\nA: Answer {i}.\n" for i in range(1, 4))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    store = ProjectStore(tmp_path / "projects", "trial")
    service = JobService(store, CONFIG)
    monkeypatch.setattr(service, "_ensure_worker", lambda: None)
    project = store.create("Test", TEXT)
    yield store, service, project
    service.close()


def seed_records(store, project):
    p = store.load(project["id"])
    settings = GenerationSettings.model_validate(p["settings"])
    p["records"] = {}
    for raw in p["items"]:
        item = QuestionItem.model_validate(raw)
        actual = effective_settings(item, settings)
        p["records"][item.id] = {"id": item.id, "duration_frames": 48000,
            "topic": item.topic, "part": item.part, "marker": item.answer,
            "question": item.question, "cues": item.cues,
            "answer": item.answer if actual.mode == "qa" else "", "mode": actual.mode,
            "model_signature": model_signature(CONFIG),
            "input_signature": synthesis_signature(item, settings)}
    p["last_selection"] = [item["id"] for item in p["items"]]
    store.save(p)
    return p


def until(predicate, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.01)
    assert predicate(), "background state transition did not arrive"


def test_edit_invalidates_only_changed_item_audio(setup):
    store, _, project = setup
    p = seed_records(store, project)
    ids = [x["id"] for x in p["items"]]
    changed = [x.copy() for x in p["items"]]
    changed[0]["answer"] = "A different answer."
    saved = store.update(p["id"], {"items": changed})
    assert set(saved["records"]) == set(ids[1:])
    assert saved["last_selection"] == ids
    assert "A different answer." in saved["text"]


def test_topic_only_edit_preserves_audio_and_updates_metadata(setup):
    store, _, project = setup
    p = seed_records(store, project)
    changed = [x.copy() for x in p["items"]]
    changed[0].update(topic="New topic", part=3)
    saved = store.update(p["id"], {"items": changed})
    assert set(saved["records"]) == set(p["records"])
    assert saved["records"][changed[0]["id"]]["topic"] == "New topic"
    assert saved["records"][changed[0]["id"]]["part"] == 3


def test_changed_voice_invalidates_published_audio_but_keeps_selection(setup):
    store, _, project = setup
    p = seed_records(store, project)
    settings = p["settings"] | {"answer_voice": "af_heart"}
    saved = store.update(p["id"], {"settings": settings})
    assert saved["records"] == {}
    assert saved["last_selection"] == p["last_selection"]


def test_single_item_forced_regeneration_keeps_other_exported_tracks(setup):
    store, service, project = setup
    p = seed_records(store, project)
    ids = p["last_selection"]
    plan = service.preview(p["id"], [ids[1]], force=True)
    assert plan["range_uncertain"] and plan["requires_confirmation"]
    job = service.start(p["id"], [ids[1]], force=True,
                        expected_revision=plan["revision"], confirm_regeneration=True)
    assert job["item_ids"] == [ids[1]]
    assert job["export_item_ids"] == ids
    assert set(job["records"]) == {ids[0], ids[2]}
    assert store.load(p["id"])["last_selection"] == ids


def test_pronunciation_edit_recovers_successful_range_before_invalidating_exports(setup):
    store, service, project = setup
    p = seed_records(store, project)
    ids = p["last_selection"]
    p["exports"] = {"tracks": [{"id": sid} for sid in ids]}
    p["last_selection"] = [ids[0]]  # A newer cancelled attempt is not the successful compilation.
    store.save(p)
    changed = [dict(raw) for raw in p["items"]]
    changed[1]["pronunciations"] = {"Answer": "Reply"}
    saved = store.update(p["id"], {"items": changed})
    assert saved["last_export_item_ids"] == ids and saved["exports"] is None
    assert set(saved["records"]) == {ids[0], ids[2]}
    plan = service.preview(p["id"], [ids[1]], force=True)
    assert not plan["requires_confirmation"] and plan["generate_count"] == 1
    job = service.start(p["id"], [ids[1]], force=True)
    assert job["item_ids"] == [ids[1]] and job["export_item_ids"] == ids
    request = service.requests.get(timeout=1)
    assert request["force_item_ids"] == [ids[1]]


def test_successful_range_survives_new_cancelled_selection_and_nonmember_stays_single(setup):
    store, service, project = setup
    p = seed_records(store, project)
    ids = p["last_selection"]
    p["last_export_item_ids"] = ids[:2]
    p["last_selection"] = ids[1:]
    store.save(p)
    plan = service.preview(p["id"], [ids[0]], force=True)
    assert plan["export_item_ids"] == ids[:2]
    single = service.preview(p["id"], [ids[2]], force=True)
    assert single["export_item_ids"] == [ids[2]] and single["export_count"] == 1


def test_other_changed_items_require_confirmation_and_are_not_forced(setup, monkeypatch):
    store, service, project = setup
    p = seed_records(store, project)
    ids = p["last_selection"]
    p["last_export_item_ids"] = ids
    store.save(p)
    changed = [dict(raw) for raw in p["items"]]
    changed[1]["answer"] = "Different answer."
    store.update(p["id"], {"items": changed})
    plan = service.preview(p["id"], [ids[0]], force=True)
    assert plan["requires_confirmation"] and plan["generate_item_ids"] == ids[:2]
    with pytest.raises(ValueError, match="确认"):
        service.start(p["id"], [ids[0]], force=True)
    job = service.start(p["id"], [ids[0]], force=True,
                        expected_revision=plan["revision"], confirm_regeneration=True)
    assert job["item_ids"] == ids[:2] and job["export_item_ids"] == ids
    assert service.requests.get(timeout=1)["force_item_ids"] == [ids[0]]


def test_edited_legacy_range_without_successful_export_needs_confirmation(setup):
    store, service, project = setup
    p = seed_records(store, project)
    changed = [dict(raw) for raw in p["items"]]
    changed[1]["answer"] = "Different answer."
    saved = store.update(p["id"], {"items": changed})
    plan = service.preview(p["id"], [changed[1]["id"]], force=True)
    assert saved["last_export_range_uncertain"] and plan["range_uncertain"]
    assert plan["requires_confirmation"] and plan["export_count"] == 3


@pytest.mark.parametrize("status", ["cancelled", "failed", "idle"])
def test_unedited_legacy_multitrack_fallback_always_requires_confirmation(setup, status):
    store, service, project = setup
    p = seed_records(store, project)
    p["job"]["status"] = status
    store.save(p)
    sid = p["items"][1]["id"]
    plan = service.preview(p["id"], [sid], force=True)
    assert plan["range_uncertain"] and plan["requires_confirmation"]
    assert plan["export_item_ids"] == p["last_selection"]
    with pytest.raises(ValueError, match="确认"):
        service.start(p["id"], [sid], force=True)
    assert service.active is None


def test_dispatch_failure_marks_failed_releases_admission_and_can_retry(setup, monkeypatch):
    store, service, project = setup
    original_dispatch = service._dispatch
    monkeypatch.setattr(service, "_dispatch", lambda _: (_ for _ in ()).throw(OSError("start denied")))
    with pytest.raises(ValueError, match="无法启动"):
        service.start(project["id"])
    saved = store.load(project["id"])
    assert saved["job"]["status"] == "failed" and service.active is None
    assert "ended_at" in saved["job"] and saved["job"]["estimate"]["remaining_seconds"] is None
    monkeypatch.setattr(service, "_dispatch", original_dispatch)
    retried = service.start(project["id"])
    assert retried["status"] == "queued" and service.is_busy


def test_cache_change_after_preflight_invalidates_confirmed_plan(setup, monkeypatch):
    store, service, project = setup
    p = seed_records(store, project)
    ids = p["last_selection"]
    p["last_export_item_ids"] = ids
    p["records"].pop(ids[1])
    store.save(p)
    monkeypatch.setattr("app.engine.read_speech_cache", lambda *args, **kwargs: {"valid": True})
    before = service.preview(p["id"], [ids[0]], force=True)
    monkeypatch.setattr("app.engine.read_speech_cache", lambda *args, **kwargs: None)
    with pytest.raises(ValueError, match="已变化"):
        service.start(p["id"], [ids[0]], force=True,
                      expected_revision=before["revision"], confirm_regeneration=True)


def test_resume_single_item_regeneration_keeps_full_export_selection(setup):
    store, service, project = setup
    p = seed_records(store, project)
    ids = p["last_selection"]
    plan = service.preview(p["id"], [ids[1]], force=True)
    service.start(p["id"], [ids[1]], force=True,
                  expected_revision=plan["revision"], confirm_regeneration=True)
    cancelled = store.load(p["id"])
    cancelled["job"]["status"] = "cancelled"
    store.save(cancelled)
    service.active = None
    resumed = service.start(p["id"], resume=True)
    assert resumed["item_ids"] == [ids[1]]
    assert resumed["export_item_ids"] == ids
    assert set(resumed["records"]) == {ids[0], ids[2]}


def test_start_reuses_identical_cache_path_and_changes_when_voice_changes(setup):
    store, service, project = setup
    sid = project["items"][0]["id"]
    first = service.start(project["id"], [sid])
    req1 = service.requests.get(timeout=2)
    p = store.load(project["id"])
    p["job"]["status"] = "cancelled"
    store.save(p)
    service.active = None
    service.start(project["id"], [sid])
    req2 = service.requests.get(timeout=2)
    assert req1["work_dirs"] == req2["work_dirs"]
    p = store.load(project["id"])
    p["job"]["status"] = "cancelled"
    store.save(p)
    service.active = None
    store.update(p["id"], {"settings": p["settings"] | {"answer_voice": "af_heart"}})
    service.start(project["id"], [sid])
    req3 = service.requests.get(timeout=2)
    assert req3["work_dirs"] != req2["work_dirs"]
    assert first["id"] != store.load(p["id"])["job"]["id"]


def test_cancel_before_worker_receives_request_remains_set(setup):
    store, service, project = setup
    service.start(project["id"])
    service.cancel(project["id"])
    assert service.cancel_event.is_set()
    assert store.load(project["id"])["job"]["status"] == "cancelling"


def test_stale_worker_messages_cannot_modify_new_job(setup):
    store, service, project = setup
    first = service.start(project["id"])
    p = store.load(project["id"])
    p["job"]["status"] = "cancelled"
    store.save(p)
    service.active = None
    second = service.start(project["id"])
    service.responses.put({"event": "failed", "job_id": first["id"], "error": "old failure"})
    service.responses.put({"event": "loading", "job_id": second["id"]})
    until(lambda: store.load(project["id"])["job"]["status"] == "loading")
    saved = store.load(project["id"])
    assert saved["job"]["id"] == second["id"]
    assert saved["job"].get("error") is None


def prepare_export(store, service, project):
    p = seed_records(store, project)
    job = service.start(p["id"])
    p = store.load(p["id"])
    p["job"].update(status="exporting", records=p["records"].copy())
    store.save(p)
    return p, job


def fake_export(stage, name, records, check_cancel=None, progress=None, **options):
    if check_cancel:
        check_cancel()
    stage.mkdir(parents=True)
    (stage / "index.html").write_text("export", encoding="utf-8")
    return {"index": "index.html", "files": ["index.html"], "tracks": [], "total_seconds": 6}


def test_subtitle_export_failure_does_not_publish_finished_files(setup, monkeypatch):
    store, service, project = setup
    p, job = prepare_export(store, service, project)

    def subtitle_failure(*args, **kwargs):
        raise ValueError("MP3 同步字幕读回校验失败")

    monkeypatch.setattr("app.exporter.export_project", subtitle_failure)
    service._export_safe(p["id"], job["id"])
    saved = store.load(p["id"])
    assert saved["job"]["status"] == "failed"
    assert "同步字幕" in saved["job"]["error"]
    assert saved["exports"] is None and service.active is None
    assert not (store.directory(p["id"]) / "exports" / (job["id"] + ".zip")).exists()
    assert saved["records"] == p["records"]


@pytest.mark.parametrize("subtitles", [None, {"version": 1,
    "profile": "id3v2.3-uslt-lrc-sylt-v1", "status": "verified", "verified": True,
    "track_count": 1, "includes_full_mp3": True}])
def test_project_response_preserves_new_subtitle_status_and_accepts_legacy_exports(tmp_path, subtitles):
    token = "embedded-subtitle-test-token-0123456789"
    app = create_app(data_dir=tmp_path, token=token, edition="trial", model_config=CONFIG)
    with TestClient(app) as client:
        store = app.state.store
        p = store.create("Subtitle test", "Q: Why?\nA: Yes.")
        p["exports"] = {"mode": "auto", "total_seconds": 2, "files": [], "tracks": [],
                        "index": "index.html", "full_mp3": "all.mp3", "lrc": "all.lrc", "txt": "all.txt"}
        if subtitles is not None:
            p["exports"]["embedded_subtitles"] = subtitles
        store.save(p)
        response = client.get(f'/api/projects/{p["id"]}', headers={"X-App-Token": token})
        assert response.status_code == 200
        exported = response.json()["exports"]
        if subtitles is None:
            assert "embedded_subtitles" not in exported
        else:
            assert exported["embedded_subtitles"] == subtitles
        assert exported["lrc_url"].endswith("all.lrc")


def test_export_publishes_without_renaming_directory(setup, monkeypatch):
    store, service, project = setup
    p, job = prepare_export(store, service, project)
    monkeypatch.setattr("app.exporter.export_project", fake_export)
    def blocked_rename(*args, **kwargs):
        raise PermissionError("Windows directory rename denied")
    monkeypatch.setattr(Path, "rename", blocked_rename)
    service._export_safe(p["id"], job["id"])
    saved = store.load(p["id"])
    assert saved["job"]["status"] == "completed"
    assert saved["exports"]["export_id"] == job["id"]
    assert (store.directory(p["id"]) / "exports" / (job["id"] + ".zip")).is_file()


def test_cancel_during_zip_is_not_published_completed(setup, monkeypatch):
    store, service, project = setup
    p, _ = prepare_export(store, service, project)
    monkeypatch.setattr("app.exporter.export_project", fake_export)

    class CancellingZip:
        def __init__(self, archive, *args, **kwargs):
            Path(archive).write_bytes(b"ZIP")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def open(self, *args, **kwargs):
            import io
            class CancellingStream(io.BytesIO):
                def write(self, block):
                    service.cancel(p["id"])
                    return super().write(block)
            return CancellingStream()

    monkeypatch.setattr("app.service.zipfile.ZipFile", CancellingZip)
    service._export_safe(p["id"], p["job"]["id"])
    saved = store.load(p["id"])
    assert saved["job"]["status"] == "cancelled"
    assert saved["exports"] is None
    assert service.active is None


def test_old_export_failure_cannot_fail_a_new_job(setup, monkeypatch):
    store, service, project = setup
    p, old_job = prepare_export(store, service, project)
    state = store.load(p["id"])
    state["job"]["status"] = "cancelled"
    store.save(state)
    service.active = None
    current = service.start(p["id"])
    service._failure("stale export failure", (p["id"], old_job["id"]))
    service._export_safe(p["id"], old_job["id"])
    saved = store.load(p["id"])
    assert saved["job"]["id"] == current["id"]
    assert saved["job"]["status"] == "queued"
    assert service.active == (p["id"], current["id"])


def test_dead_worker_during_export_does_not_release_active_job(setup, monkeypatch):
    store, service, project = setup
    p, job = prepare_export(store, service, project)

    class DeadWorker:
        def is_alive(self):
            return False

        def join(self, **kwargs):
            pass

    service.worker = DeadWorker()
    service.exporting = service.active
    # A loading event proves the monitor has processed a queue cycle. It must
    # subsequently survive a worker-liveness timeout while export is active.
    service.responses.put({"event": "progress", "job_id": job["id"], "item_id": p["items"][0]["id"],
                           "done": 3, "total": 3, "kind": "answer", "segment": 1, "segments": 1})
    until(lambda: store.load(p["id"])["job"]["status"] == "running")
    time.sleep(.6)
    assert service.active == (p["id"], job["id"])
    assert store.load(p["id"])["job"]["status"] != "failed"


def test_restart_marks_inflight_job_recoverable_without_losing_records(setup):
    store, service, project = setup
    p = seed_records(store, project)
    service.start(p["id"])
    restarted = ProjectStore(store.root, "trial")
    saved = restarted.load(p["id"])
    assert saved["job"]["status"] == "interrupted"
    assert set(saved["records"]) == set(p["records"])


def test_export_cookie_allows_relative_media_but_not_json_api(tmp_path):
    token = "local-cookie-test-token-0123456789"
    app = create_app(data_dir=tmp_path, token=token, edition="trial", model_config=CONFIG)
    with TestClient(app) as client:
        store = app.state.store
        p = store.create("Media test", "Q: Why?\nA: Yes.")
        p = seed_records(store, p)
        export_dir = store.directory(p["id"]) / "exports" / "test"
        export_dir.mkdir(parents=True)
        (export_dir / "index.html").write_text('<audio src="track.mp3"></audio>', encoding="utf-8")
        (export_dir / "track.mp3").write_bytes(b"fake-audio")
        p["exports"] = {"export_id": "test", "mode": "auto", "files": ["index.html", "track.mp3"],
                        "tracks": [{"id": item["id"], "question": item["question"]} for item in p["items"]]}
        store.save(p)
        base = f'/api/projects/{p["id"]}/files/'
        assert client.get(base + "track.mp3").status_code == 403
        page = client.get(base + "index.html?token=" + token)
        assert page.status_code == 200
        cookie = page.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie and "path=/api/" in cookie
        audio = client.get(base + "track.mp3")
        assert audio.status_code == 200 and audio.content == b"fake-audio"
        assert client.get("/api/info").status_code == 403
        assert client.get(base + "track.mp3", headers={"Origin": "http://evil.example"}).status_code == 403


def test_trial_project_can_hold_many_pending_answers_but_generate_only_selected_ready_items(setup):
    store, service, _ = setup
    text = TEXT + "\n".join(f"Q: Pending question {i}?\nA:\n" for i in range(4, 101))
    project = store.create("Large editable bank", text)
    assert len(project["items"]) == 100
    selected = [item["id"] for item in project["items"][:3]]
    job = service.start(project["id"], selected)
    assert job["export_item_ids"] == selected
    assert job["mode"] == "auto"


def test_automatic_job_generates_blank_or_missing_answers_without_mode_selection(setup):
    store, service, _ = setup
    project = store.create("Pending", "Q: Where do you live?\nA:\n\nQ: Why?\nA: Because it is peaceful.\n\nQ: A missing answer label?")
    ids = [item["id"] for item in project["items"]]
    job = service.start(project["id"], ids)
    request = service.requests.get(timeout=2)
    assert job["mode"] == request["settings"]["mode"] == "auto"
    assert [item["answer"] for item in request["items"]] == ["", "Because it is peaceful.", ""]


@pytest.mark.parametrize("entry", ["fresh", "force", "resume"])
def test_trial_checks_full_export_selection_in_every_start_path(setup, entry):
    store, service, _ = setup
    project = store.create("Four", TEXT + "\nQ: Question four?\nA: Answer four.")
    p = seed_records(store, project)
    ids = p["last_selection"]
    if entry == "resume":
        p["job"].update(item_ids=[ids[1]], export_item_ids=ids, mode="qa", status="cancelled")
        store.save(p)
    with pytest.raises(InvalidContent):
        if entry == "fresh":
            service.start(p["id"], ids)
        elif entry == "force":
            service.start(p["id"], [ids[1]], force=True)
        else:
            service.start(p["id"], resume=True)
    assert service.active is None


@pytest.mark.parametrize("change", ["mode", "question", "signature", "model"])
def test_inherited_record_must_match_current_mode_content_and_model(setup, change):
    store, service, project = setup
    p = seed_records(store, project)
    sid = p["last_selection"][0]
    record = p["records"][sid]
    if change == "mode":
        record["mode"] = "questions"
    elif change == "question":
        record["question"] = "A different question?"
    elif change == "signature":
        record["input_signature"] = "stale"
    else:
        record["model_signature"] = "different-model"
    store.save(p)
    ids = [p["last_selection"][1]]
    plan = service.preview(p["id"], ids, force=True)
    if change == "model":
        with pytest.raises(ValueError, match="模型已更新"):
            service.start(p["id"], ids, force=True)
    job = service.start(p["id"], ids, force=True, expected_revision=plan["revision"],
                        confirm_regeneration=plan["requires_confirmation"])
    assert job["item_ids"] == p["last_selection"][:2]
    assert set(job["records"]) == {p["last_selection"][2]}


def test_legacy_qa_record_without_mode_can_be_inherited(setup):
    store, service, project = setup
    p = seed_records(store, project)
    for record in p["records"].values():
        record.pop("mode")
    store.save(p)
    plan = service.preview(p["id"], [p["last_selection"][1]], force=True)
    job = service.start(p["id"], [p["last_selection"][1]], force=True,
                        expected_revision=plan["revision"], confirm_regeneration=True)
    assert len(job["records"]) == 2


def test_export_rechecks_entire_trial_set_before_creating_files(setup, monkeypatch):
    store, service, _ = setup
    project = store.create("Four", TEXT + "\nQ: Question four?\nA: Answer four.")
    p = seed_records(store, project)
    ids = p["last_selection"]
    job = service.start(p["id"], ids[:3])
    p = store.load(p["id"])
    p["job"].update(status="exporting", export_item_ids=ids, records=p["records"].copy())
    store.save(p)
    called = []
    monkeypatch.setattr("app.exporter.export_project", lambda *args, **kwargs: called.append(True))
    service._export_safe(p["id"], job["id"])
    saved = store.load(p["id"])
    assert saved["job"]["status"] == "failed"
    assert saved["exports"] is None and not called
    assert not (store.directory(p["id"]) / "exports").exists()


def test_question_only_cache_ignores_unspoken_answer_voice_and_pause(setup):
    store, service, _ = setup
    project = store.create("Questions", "Q: Where do you live?\nA:")
    sid = project["items"][0]["id"]
    service.start(project["id"], [sid])
    request = service.requests.get(timeout=2)
    p = store.load(project["id"])
    p["job"]["status"] = "cancelled"
    store.save(p)
    service.active = None
    store.update(p["id"], {"settings": p["settings"] | {"answer_voice": "af_heart", "pause_seconds": 5}})
    service.start(p["id"], [sid])
    changed = service.requests.get(timeout=2)
    assert request["work_dirs"] == changed["work_dirs"]


def test_resume_normalizes_legacy_mode_instead_of_requiring_migration(setup):
    store, service, project = setup
    service.start(project["id"], [project["items"][0]["id"]])
    p = store.load(project["id"])
    p["job"].update(status="cancelled", mode="questions")
    p["settings"]["mode"] = "questions"
    store.save(p)
    service.active = None
    job = service.start(p["id"], resume=True)
    assert job["mode"] == store.load(p["id"])["settings"]["mode"] == "auto"
    assert job["item_ids"] == [project["items"][0]["id"]]


def test_legacy_mode_argument_cannot_hide_long_answers_in_new_jobs(setup):
    store, service, _ = setup
    project = store.create("Forged", "Q: Why?\nA: " + "word " * 301)
    project["settings"]["mode"] = "questions"
    store.save(project)
    with pytest.raises(InvalidContent):
        service.start(project["id"])
    assert service.active is None


@pytest.mark.parametrize("entry", ["force", "resume", "export"])
@pytest.mark.parametrize("variant", ["original", "pronunciation"])
def test_cached_export_items_cannot_bypass_spoken_word_limits(setup, monkeypatch, entry, variant):
    store, service, project = setup
    p = store.load(project["id"])
    if variant == "original":
        p["items"][0]["answer"] = "word " * 301
    else:
        p["items"][0]["pronunciations"] = {"Answer": "word " * 301}
    store.save(p)
    p = seed_records(store, p)
    ids = p["last_selection"]
    if entry == "force":
        with pytest.raises(InvalidContent):
            service.start(p["id"], [ids[1]], force=True)
    elif entry == "resume":
        p["job"].update(status="cancelled", mode="qa", item_ids=[ids[1]], export_item_ids=ids)
        store.save(p)
        with pytest.raises(InvalidContent):
            service.start(p["id"], resume=True)
    else:
        job = service.start(p["id"], [ids[1]])
        p = store.load(p["id"])
        p["job"].update(status="exporting", export_item_ids=ids, records=p["records"].copy())
        store.save(p)
        called = []
        monkeypatch.setattr("app.exporter.export_project", lambda *args, **kwargs: called.append(True))
        service._export_safe(p["id"], job["id"])
        assert store.load(p["id"])["job"]["status"] == "failed" and not called


def test_pre_mode_interrupted_job_can_resume_with_existing_qa_cache(setup):
    store, service, project = setup
    p = seed_records(store, project)
    ids = p["last_selection"]
    for record in p["records"].values():
        record.pop("mode")
    p["settings"].pop("mode")
    p["job"].update(status="interrupted", item_ids=[ids[1]], export_item_ids=ids,
                    revision=store.revision(p, CONFIG["sha256"]))
    store.save(p)
    job = service.start(p["id"], resume=True)
    assert job["mode"] == "auto" and job["export_item_ids"] == ids
    assert len(job["records"]) == 2


def published_manifest(project, *, legacy=False):
    mode = project["settings"].get("mode", "qa")
    result = {"export_id": "existing", "tracks": [{"id": item["id"], "question": item["question"],
                                                   **({} if legacy else {"mode": effective_settings(QuestionItem.model_validate(item), project["settings"]).mode})}
                                                  for item in project["items"]]}
    if not legacy:
        result["mode"] = mode
    return result


@pytest.mark.parametrize("mode", ["qa", "questions"])
def test_published_full_project_cannot_bypass_trial_compilation_limit_but_legal_preview_works(setup, mode):
    store, service, _ = setup
    project = store.create("Copied full project", TEXT + "\nQ: Fourth question?\nA: Fourth answer.")
    project["settings"]["mode"] = mode
    store.save(project)
    p = seed_records(store, project)
    p["exports"] = published_manifest(p)
    with pytest.raises(InvalidContent):
        service.validate_published_export(p)
    sid = p["items"][0]["id"]
    assert service.validate_audio_record(p, sid) is p["records"][sid]


def test_existing_preview_and_export_recheck_pronunciation_limits(setup):
    store, service, project = setup
    p = store.load(project["id"])
    p["items"][0]["pronunciations"] = {"Answer": "word " * 301}
    store.save(p)
    p = seed_records(store, p)
    p["exports"] = published_manifest(p)
    with pytest.raises(InvalidContent):
        service.validate_published_export(p)
    with pytest.raises(InvalidContent):
        service.validate_audio_record(p, p["items"][0]["id"])


def test_legacy_published_qa_without_mode_stays_playable_after_model_update(setup):
    store, service, project = setup
    project["settings"]["mode"] = "qa"
    store.save(project)
    p = seed_records(store, project)
    for record in p["records"].values():
        record.pop("mode")
        record["model_signature"] = "an-earlier-model"
    p["exports"] = published_manifest(p, legacy=True)
    assert service.validate_published_export(p) is p["exports"]
    sid = p["items"][0]["id"]
    assert service.validate_audio_record(p, sid) is p["records"][sid]


@pytest.mark.parametrize("change", ["mode", "mixed_track", "question", "order", "duplicate", "stale_record"])
def test_published_manifest_must_match_current_items_and_mode(setup, change):
    store, service, project = setup
    p = seed_records(store, project)
    p["exports"] = published_manifest(p)
    if change == "mode":
        p["exports"]["mode"] = "questions"
    elif change == "mixed_track":
        p["exports"]["tracks"][0]["mode"] = "questions"
    elif change == "question":
        p["exports"]["tracks"][0]["question"] = "A different question?"
    elif change == "order":
        p["exports"]["tracks"].reverse()
    elif change == "duplicate":
        p["exports"]["tracks"][1] = p["exports"]["tracks"][0].copy()
    else:
        p["records"][p["items"][0]["id"]]["input_signature"] = "stale"
    with pytest.raises(ValueError):
        service.validate_published_export(p)


def test_question_only_download_ignores_unspoken_answer_length(setup):
    store, service, _ = setup
    project = store.create("Questions", "Q: Why?\nA: " + "unspoken " * 1000)
    project["settings"]["mode"] = "questions"
    store.save(project)
    p = seed_records(store, project)
    p["exports"] = published_manifest(p)
    assert service.validate_published_export(p) is p["exports"]
    assert service.validate_audio_record(p, p["items"][0]["id"])["answer"] == ""


@pytest.mark.parametrize("variant", ["four_qa", "four_questions", "long_answer", "pronunciation"])
def test_real_media_routes_recheck_copied_full_project_limits(tmp_path, variant):
    token = "copied-full-project-test-token-0123456789"
    app = create_app(data_dir=tmp_path, token=token, edition="trial", model_config=CONFIG)
    with TestClient(app) as client:
        store = app.state.store
        text = TEXT + ("\nQ: Fourth question?\nA: Fourth answer." if variant.startswith("four_") else "")
        project = store.create("Earlier full-edition project", text)
        if variant == "four_questions":
            project["settings"]["mode"] = "questions"
            store.save(project)
        if variant == "long_answer":
            project["items"][0]["answer"] = "word " * 301
        elif variant == "pronunciation":
            project["items"][0]["pronunciations"] = {"Answer": "word " * 301}
        store.save(project)
        p = seed_records(store, project)
        # These stand-in files exercise the actual authenticated HTTP download
        # routes; generation and audio validity are covered separately.
        export_root = store.directory(p["id"]) / "exports"
        exported = export_root / "existing"
        exported.mkdir(parents=True)
        (exported / "index.html").write_text("Earlier export", encoding="utf-8")
        (exported / "track.mp3").write_bytes(b"earlier-mp3")
        (export_root / "existing.zip").write_bytes(b"earlier-zip")
        cached = store.directory(p["id"]) / "cache" / "earlier" / "track.wav"
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b"earlier-wav")
        for record in p["records"].values():
            record["track_path"] = str(cached)
        p["exports"] = published_manifest(p)
        p["exports"]["files"] = ["index.html", "track.mp3"]
        if variant == "four_qa":
            for record in p["records"].values():
                record.pop("mode")  # Published legacy records remain supported.
        store.save(p)
        headers = {"x-app-token": token}
        base = f'/api/projects/{p["id"]}'
        for suffix in ["/files/index.html", "/files/track.mp3", "/export"]:
            response = client.get(base + suffix, headers=headers)
            assert response.status_code == 400
            assert response.json()["valid"] is False
        # A single short preview is still a legitimate one-question operation.
        legal = p["items"][1]["id"]
        assert client.get(base + "/audio/" + legal, headers=headers).status_code == 200
        first = p["items"][0]["id"]
        response = client.get(base + "/audio/" + first, headers=headers)
        assert response.status_code == (200 if variant.startswith("four_") else 400)


def test_legacy_question_only_compilation_rebuilds_answered_tracks_and_keeps_blank_track(setup):
    store, service, _ = setup
    p = store.create("Earlier project", "Q: First?\nA: First answer.\nQ: Second?\nA:\nQ: Third?\nA: Third answer.")
    p["settings"]["mode"] = "questions"
    store.save(p)
    p = seed_records(store, p)
    ids = p["last_selection"]
    old_cache_sentinel = store.directory(p["id"]) / "cache" / "preserve.wav"
    old_cache_sentinel.parent.mkdir()
    old_cache_sentinel.write_bytes(b"preserved old recording")
    plan = service.preview(p["id"], [ids[0]], force=True)
    assert plan["requires_confirmation"]
    job = service.start(p["id"], [ids[0]], force=True,
                        expected_revision=plan["revision"], confirm_regeneration=True)
    assert job["item_ids"] == [ids[0], ids[2]]
    assert job["export_item_ids"] == ids
    assert set(job["records"]) == {ids[1]}
    saved = store.load(p["id"])
    assert saved["settings"]["mode"] == "auto"
    assert ids[0] not in saved["records"] and ids[2] not in saved["records"]
    assert old_cache_sentinel.read_bytes() == b"preserved old recording"


def test_mixed_published_export_validates_actual_modes_and_spoken_totals(setup):
    store, service, _ = setup
    p = store.create("Mixed", "Q: First?\nA: First answer.\nQ: Second?\nA:\nQ: Third?")
    p = seed_records(store, p)
    p["exports"] = published_manifest(p)
    assert p["exports"]["mode"] == "auto"
    assert [track["mode"] for track in p["exports"]["tracks"]] == ["qa", "questions", "questions"]
    assert service.validate_published_export(p) is p["exports"]
    for item in p["items"]:
        assert service.validate_audio_record(p, item["id"]) is p["records"][item["id"]]
    p["exports"]["tracks"][1]["mode"] = "qa"
    with pytest.raises(ValueError):
        service.validate_published_export(p)


def test_answer_addition_or_removal_rebuilds_only_affected_tracks_in_same_compilation(setup):
    store, service, _ = setup
    p = store.create("Mixed", "Q: First?\nA: First answer.\nQ: Second?\nA:\nQ: Third?\nA: Third answer.")
    p = seed_records(store, p)
    ids = p["last_selection"]
    changed = [dict(item) for item in p["items"]]
    changed[0]["answer"] = ""
    changed[1]["answer"] = "Now the second question has an answer."
    saved = store.update(p["id"], {"items": changed})
    assert set(saved["records"]) == {ids[2]}
    plan = service.preview(p["id"], [ids[0]], force=True)
    assert plan["requires_confirmation"]
    job = service.start(p["id"], [ids[0]], force=True,
                        expected_revision=plan["revision"], confirm_regeneration=True)
    assert job["item_ids"] == ids[:2]
    assert job["export_item_ids"] == ids
    assert set(job["records"]) == {ids[2]}


def test_final_new_export_cannot_be_downgraded_to_legacy_question_mode(setup, monkeypatch):
    store, service, project = setup
    p = seed_records(store, project)
    job = service.start(p["id"])
    p = store.load(p["id"])
    p["settings"]["mode"] = "questions"
    p["job"].update(status="exporting", mode="questions", settings=p["settings"],
                    records=p["records"].copy(), revision=store.revision(p, CONFIG["sha256"]))
    store.save(p)
    called = []
    monkeypatch.setattr("app.exporter.export_project", lambda *args, **kwargs: called.append(True))
    service._export_safe(p["id"], job["id"])
    assert store.load(p["id"])["job"]["status"] == "failed"
    assert not called


def seed_wait_records(store, project):
    p = seed_records(store, project)
    settings = GenerationSettings.model_validate(p["settings"])
    for raw in p["items"]:
        item = QuestionItem.model_validate(raw)
        record = p["records"][item.id]
        frames = unanswered_wait_seconds(item, settings) * RATE
        record.update(response_wait_frames=frames, duration_frames=48000 + frames,
                      question_frames=48000 if record["mode"] == "questions" else 24000,
                      answer_frames=0 if record["mode"] == "questions" else 24000,
                      audio_sha256="render-audio", speech_audio_sha256="speech-audio")
        record["render_signature"] = render_signature(record)
    store.save(p)
    return p


def wait_project(store):
    p = store.create("Wait test", "Part: 1\nQ: Where?\nPart: 2\nQ: Describe a trip.\nQ: Why do people travel?\nA: To relax.")
    p["settings"]["unanswered_pause_seconds"] = {"part1": 20, "part2": 120, "part3": 60, "unclassified": 10}
    store.save(p)
    return p


def test_wait_settings_change_keeps_speech_work_directory_and_rebuilds_only_changed_render(setup):
    store, service, _ = setup
    p = wait_project(store)
    p = seed_wait_records(store, p)
    ids = p["last_selection"]
    service.start(p["id"], [ids[0]])
    before = service.requests.get(timeout=2)
    p = store.load(p["id"])
    p["job"]["status"] = "cancelled"
    store.save(p)
    service.active = None
    changed = p["settings"]["unanswered_pause_seconds"] | {"part1": 45}
    saved = store.update(p["id"], {"settings": p["settings"] | {"unanswered_pause_seconds": changed}})
    assert set(saved["records"]) == set(ids[1:])
    job = service.start(p["id"], [ids[0]], force=True)
    after = service.requests.get(timeout=2)
    assert after["work_dirs"] == before["work_dirs"]
    assert after["settings"]["unanswered_pause_seconds"] == changed
    assert job["item_ids"] == [ids[0]] and job["export_item_ids"] == [ids[0]]


@pytest.mark.parametrize("entry", ["force", "resume"])
def test_changed_wait_inherited_record_is_recomposed_in_full_selection(setup, entry):
    store, service, _ = setup
    p = seed_wait_records(store, wait_project(store))
    ids = p["last_selection"]
    # Simulate a recovered setting change without passing through update().
    p["settings"]["unanswered_pause_seconds"]["part2"] = 150
    if entry == "resume":
        p["job"].update(status="cancelled", item_ids=[ids[0]], export_item_ids=ids)
    store.save(p)
    plan = service.preview(p["id"], [ids[0]], force=entry == "force", resume=entry == "resume")
    assert plan["requires_confirmation"]  # This synthetic cache has no speech WAVs to reuse.
    job = service.start(p["id"], [ids[0]], force=entry == "force", resume=entry == "resume",
                        expected_revision=plan["revision"], confirm_regeneration=True)
    assert job["item_ids"] == ids[:2]
    assert job["export_item_ids"] == ids
    assert set(job["records"]) == {ids[2]}
    assert job["disk_estimate"]["response_wait_seconds"] == 170


def test_waited_preview_export_and_published_download_share_the_same_validation(setup):
    store, service, _ = setup
    p = seed_wait_records(store, wait_project(store))
    p["exports"] = published_manifest(p)
    for track in p["exports"]["tracks"]:
        record = p["records"][track["id"]]
        track.update(response_wait_frames=record["response_wait_frames"], render_signature=record["render_signature"])
    assert service.validate_published_export(p) is p["exports"]
    for item in p["items"]:
        assert service.validate_audio_record(p, item["id"]) is p["records"][item["id"]]
    p["exports"]["tracks"][0]["response_wait_frames"] = 0
    with pytest.raises(ValueError, match="等待"):
        service.validate_published_export(p)
    p["settings"]["unanswered_pause_seconds"]["part1"] = 0
    with pytest.raises(ValueError):
        service.validate_audio_record(p, p["items"][0]["id"])


def test_legacy_missing_wait_fields_mean_zero_and_preserve_download(setup):
    store, service, _ = setup
    p = store.create("Earlier", "Q: Where?\nQ: Why?\nA: For fun.")
    p["settings"].pop("unanswered_pause_seconds")
    store.save(p)
    p = seed_records(store, p)
    p["exports"] = published_manifest(p)
    assert service.validate_published_export(p) is p["exports"]
    assert service.validate_audio_record(p, "q0001") is p["records"]["q0001"]
    p["settings"]["unanswered_pause_seconds"]["unclassified"] = 5
    with pytest.raises(ValueError):
        service.validate_audio_record(p, "q0001")
    with pytest.raises(ValueError):
        service.validate_published_export(p)


@pytest.mark.parametrize("field,value", [("response_wait_frames", True), ("response_wait_frames", 0), ("render_signature", "stale")])
def test_published_wait_fields_cannot_be_forged_independently(setup, field, value):
    store, service, _ = setup
    p = seed_wait_records(store, wait_project(store))
    p["exports"] = published_manifest(p)
    for track in p["exports"]["tracks"]:
        record = p["records"][track["id"]]
        track.update(response_wait_frames=record["response_wait_frames"], render_signature=record["render_signature"])
    p["exports"]["tracks"][0][field] = value
    with pytest.raises(ValueError):
        service.validate_published_export(p)


def test_disk_estimate_explicitly_counts_pcm_mp3_and_zip_wait_space():
    settings = GenerationSettings(unanswered_pause_seconds={"part1": 600})
    unanswered = QuestionItem(id="q", part=1, question="Why?", answer="")
    answered = QuestionItem(id="a", part=1, question="Why?", answer="For fun.")
    zero = estimate_disk_space([unanswered], GenerationSettings())
    waited = estimate_disk_space([unanswered], settings)
    assert waited["response_wait_seconds"] == 600
    assert waited["derived_pcm_bytes"] >= 600 * RATE * 4
    assert waited["individual_mp3_bytes"] >= 600 * 16000
    assert waited["compilation_mp3_bytes"] >= 600 * 16000
    assert waited["zip_bytes"] >= waited["individual_mp3_bytes"] + waited["compilation_mp3_bytes"]
    assert waited["required_bytes"] > zero["required_bytes"]
    assert estimate_disk_space([answered], settings) == estimate_disk_space([answered], GenerationSettings())


def test_disk_guard_blocks_long_wait_before_worker_start(setup, monkeypatch):
    from collections import namedtuple
    store, service, _ = setup
    p = wait_project(store)
    p["settings"]["unanswered_pause_seconds"]["part1"] = 600
    store.save(p)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr("app.service.shutil.disk_usage", lambda _: usage(100_000_000, 40_000_000, 60_000_000))
    with pytest.raises(ValueError, match="磁盘"):
        service.start(p["id"], [p["items"][0]["id"]])
    assert service.active is None
    assert store.load(p["id"])["job"]["status"] == "idle"


@pytest.mark.parametrize("change", ["job_wait", "record_wait", "part"])
def test_final_export_rechecks_wait_contract_even_with_a_current_revision(setup, change):
    store, service, _ = setup
    p = seed_wait_records(store, wait_project(store))
    service.start(p["id"])
    p = store.load(p["id"])
    p["job"]["records"] = p["records"].copy()
    if change == "job_wait":
        p["job"]["settings"]["unanswered_pause_seconds"]["part1"] = 40
    elif change == "record_wait":
        p["job"]["records"]["q0001"]["response_wait_frames"] = 0
    else:
        p["items"][0]["part"] = 3
    p["job"]["revision"] = store.revision(p, CONFIG["sha256"])
    with pytest.raises(ValueError):
        service._export_selection(p, p["job"])
