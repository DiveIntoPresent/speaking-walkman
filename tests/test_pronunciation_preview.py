"""Short-word preview isolation, resource limits and worker reuse regressions."""
import copy
import os
from pathlib import Path
import queue
import threading
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.domain import GenerationSettings, QuestionItem
from app.engine import worker_main
from app.server import create_app
from app.service import JobService, PREVIEW_TIMEOUT_SECONDS
from app.store import ProjectStore


CONFIG = {"id": "preview-test", "sha256": "model-test", "voices_sha256": "voices-test"}


class LocalQueue(queue.Queue):
    def cancel_join_thread(self):
        pass
    def close(self):
        pass


class LocalContext:
    Queue = LocalQueue
    Event = threading.Event


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr("app.service.mp.get_context", lambda _: LocalContext())
    store = ProjectStore(tmp_path / "projects", "trial")
    service = JobService(store, CONFIG)
    monkeypatch.setattr(service, "_ensure_worker", lambda: None)
    project = store.create("Original", "Q: Is AI useful?\nA: AI can help people learn.")
    yield store, service, project
    service.worker = None
    service.close()


def payload(project, **changes):
    return {"item_id": project["items"][0]["id"], "draft": project["items"][0],
            "source": "AI", "replacement": "A I", "variant": "adjusted", "voice_role": "answer",
            "settings": project["settings"], "client_revision": "draft-1", **changes}


def until(fn):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        if fn():
            return
        time.sleep(.01)
    assert fn()


def test_preview_uses_unsaved_draft_without_modifying_project_or_eta(setup):
    store, service, project = setup
    before = copy.deepcopy(store.load(project["id"]))
    draft = {**project["items"][0], "answer": "NASA works in space."}
    value = service.start_pronunciation_preview(project["id"], **payload(project, draft=draft,
                                              source="NASA", replacement="N A S A"))
    request = service.requests.get(timeout=1)
    assert request["kind"] == "pronunciation_preview" and request["text"] == "N A S A"
    assert request["voice"] == "am_michael"
    assert service.active is None and service.preview_active == value["id"] and service.is_busy
    assert store.load(project["id"]) == before
    assert service.estimator is None and service.history.values == {}
    with pytest.raises(ValueError, match="已有任务"):
        service.start(project["id"])
    Path(request["path"]).write_bytes(b"RIFF" + b"x" * 100)
    service.responses.put({"job_id": value["id"], "event": "preview_done"})
    until(lambda: not service.is_busy)
    result = service.get_pronunciation_preview(project["id"], value["id"])
    assert result["status"] == "completed" and result["audio_url"].endswith("/audio")
    assert "path" not in result and "text" not in result
    assert store.load(project["id"]) == before


@pytest.mark.parametrize("changes", [
    {"source": "A"}, {"source": "unknown"}, {"source": ""}, {"replacement": ""},
    {"replacement": "word " * 21}, {"replacement": "a" * 201},
    {"replacement": "你好"}, {"variant": "other"}, {"voice_role": "other"},
    {"item_id": "missing"}, {"draft": {"id": "other", "question": "AI?", "answer": "AI."}},
    {"settings": {"speed": 100}},
])
def test_invalid_preview_never_dispatches(setup, changes):
    store, service, project = setup
    with pytest.raises((ValueError, KeyError)):
        service.start_pronunciation_preview(project["id"], **payload(project, **changes))
    assert not service.is_busy and service.requests.empty()


def test_cancel_keeps_exclusion_until_worker_ack_and_deletes_audio(setup):
    store, service, project = setup
    value = service.start_pronunciation_preview(project["id"], **payload(project))
    request = service.requests.get(timeout=1)
    cancelled = service.cancel_pronunciation_preview(project["id"], value["id"])
    assert cancelled["status"] == "cancelling" and service.is_busy
    with pytest.raises(ValueError):
        service.start_pronunciation_preview(project["id"], **payload(project))
    Path(request["path"]).write_bytes(b"x" * 100)
    service.responses.put({"job_id": value["id"], "event": "preview_done"})
    until(lambda: not service.is_busy)
    assert not Path(request["path"]).exists()
    assert service.get_pronunciation_preview(project["id"], value["id"])["status"] == "cancelled"
    new = service.start_pronunciation_preview(project["id"], **payload(project, client_revision="draft-2"))
    service.responses.put({"job_id": value["id"], "event": "failed", "error": "late"})
    time.sleep(.05)
    assert service.preview_active == new["id"]


def test_timeout_stops_worker_and_preserves_draft_project(setup, monkeypatch):
    store, service, project = setup
    before = store.load(project["id"])
    value = service.start_pronunciation_preview(project["id"], **payload(project))
    stopped = []
    monkeypatch.setattr(service, "_stop_worker", lambda: stopped.append(True))
    with service.lock:
        service.previews[value["id"]]["started"] -= PREVIEW_TIMEOUT_SECONDS + 1
        service._check_worker_health()
    assert stopped and not service.is_busy
    assert service.get_pronunciation_preview(project["id"], value["id"])["status"] == "failed"
    assert store.load(project["id"]) == before


def test_expired_preview_and_cross_project_access_are_rejected(setup):
    store, service, project = setup
    value = service.start_pronunciation_preview(project["id"], **payload(project))
    service._finish_pronunciation_preview("cancelled")
    other = store.create("Other", "Q: Why?\nA: Yes.")
    with pytest.raises(KeyError):
        service.get_pronunciation_preview(other["id"], value["id"])
    service.previews[value["id"]]["created_at"] -= 601
    with pytest.raises(KeyError):
        service.get_pronunciation_preview(project["id"], value["id"])


def test_failed_worker_stop_does_not_release_mutual_exclusion(setup, monkeypatch):
    store, service, project = setup
    value = service.start_pronunciation_preview(project["id"], **payload(project))
    def cannot_stop():
        service._worker_shutdown_failed = True
        raise RuntimeError("Cannot terminate worker")
    monkeypatch.setattr(service, "_stop_worker", cannot_stop)
    with service.lock:
        service.previews[value["id"]]["started"] -= PREVIEW_TIMEOUT_SECONDS + 1
        service._check_worker_health()
    assert service.is_busy and service.preview_active == value["id"]
    assert service.get_pronunciation_preview(project["id"], value["id"])["status"] == "failed"
    with pytest.raises(ValueError):
        service.start(project["id"])


def test_preview_cache_is_bounded_and_owned_files_only(setup, monkeypatch):
    store, service, project = setup
    monkeypatch.setattr("app.service.PREVIEW_CACHE_BYTES", 100)
    root = service.preview_root
    first, second = root / ("a" * 32 + ".wav"), root / ("b" * 32 + ".wav")
    first.write_bytes(b"x" * 60)
    second.write_bytes(b"x" * 60)
    unknown = root / "not-a-preview.wav"
    unknown.write_bytes(b"preserved")
    os.utime(unknown, (1, 1))
    service._cleanup_previews()
    assert sum(path.stat().st_size for path in [first, second] if path.exists()) <= 100
    assert unknown.read_bytes() == b"preserved"


def test_locked_cancelled_preview_is_deferred_without_stranding_busy(setup, monkeypatch):
    store, service, project = setup
    value = service.start_pronunciation_preview(project["id"], **payload(project))
    request = service.requests.get(timeout=1)
    path = Path(request["path"])
    path.write_bytes(b"RIFF" + b"x" * 100)
    original_unlink = Path.unlink
    def locked_unlink(self, *args, **kwargs):
        if self == path:
            raise PermissionError("audio reader holds file")
        return original_unlink(self, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked_unlink)
        service.cancel_pronunciation_preview(project["id"], value["id"])
        service.responses.put({"job_id": value["id"], "event": "cancelled"})
        until(lambda: not service.is_busy)
        assert service.get_pronunciation_preview(project["id"], value["id"])["status"] == "cancelled"
        assert path in service._preview_cleanup_pending and path.exists()
        # The stale media handle must not block normal generation.
        job = service.start(project["id"])
        assert job["status"] == "queued"
    service._cleanup_previews()
    assert not path.exists() and path not in service._preview_cleanup_pending


def test_locked_cache_reserves_space_before_starting_new_preview(setup, monkeypatch):
    store, service, project = setup
    monkeypatch.setattr("app.service.PREVIEW_CACHE_BYTES", 100)
    monkeypatch.setattr("app.service.PREVIEW_CLIP_BYTES", 64)
    path = service.preview_root / ("c" * 32 + ".wav")
    path.write_bytes(b"x" * 60)
    original_unlink = Path.unlink
    def locked_unlink(self, *args, **kwargs):
        if self == path:
            raise PermissionError("audio reader holds file")
        return original_unlink(self, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked_unlink)
        with pytest.raises(ValueError, match="占用"):
            service.start_pronunciation_preview(project["id"], **payload(project))
        assert not service.is_busy and service.requests.empty()
    value = service.start_pronunciation_preview(project["id"], **payload(project))
    assert value["status"] == "queued" and not path.exists()
    assert service.requests.get(timeout=1)["max_audio_bytes"] == 64


def test_preview_then_generation_reuses_one_resident_model(tmp_path, monkeypatch):
    loads, spoken = [], []
    class FakeEngine:
        signature = "mock"
        def __init__(self, config, execution=None):
            loads.append(True)
        def create(self, text, voice, speed):
            spoken.append((text, voice, speed))
            return (.1 * np.sin(np.arange(7200) / 10)).astype(np.float32)
        def synthesize_item(self, item, settings, destination, cancel, progress):
            return {"id": item.id}
    monkeypatch.setattr("app.engine.SpeechEngine", FakeEngine)
    monkeypatch.setattr("app.engine.read_speech_cache", lambda *a, **k: None)
    requests, responses = queue.Queue(), queue.Queue()
    base = {"execution_profile": {"provider": "CPUExecutionProvider", "threads": 4}}
    for index in range(2):
        requests.put({**base, "job_id": f"preview-{index}", "kind": "pronunciation_preview",
                      "text": "A I", "voice": "af_heart", "speed": 1.0,
                      "path": str(tmp_path / f"{index}.wav")})
    item = QuestionItem(id="q1", question="AI?", answer="AI helps.")
    requests.put({**base, "job_id": "formal", "items": [item.model_dump()], "edition": "trial",
                  "settings": GenerationSettings().model_dump(), "work_dirs": {"q1": str(tmp_path / "formal")}})
    requests.put(None)
    worker_main(requests, responses, threading.Event(), {})
    assert len(loads) == 1 and len(spoken) == 2
    events = list(responses.queue)
    assert sum(row["event"] == "preview_done" for row in events) == 2
    assert any(row["event"] == "done" and row["job_id"] == "formal" for row in events)
    assert not any(row["event"] == "segment_end" and row["job_id"].startswith("preview") for row in events)


def test_force_single_never_forces_other_inherited_cache_recomposition(tmp_path, monkeypatch):
    synthesized, read = [], []
    class FakeEngine:
        signature = "mock"
        def __init__(self, config, execution=None):
            pass
        def synthesize_item(self, item, *args):
            synthesized.append(item.id)
            return {"id": item.id}
    def read_cache(destination, item, *args, **kwargs):
        read.append(item.id)
        return {"id": item.id}
    monkeypatch.setattr("app.engine.SpeechEngine", FakeEngine)
    monkeypatch.setattr("app.engine.read_speech_cache", read_cache)
    monkeypatch.setattr("app.engine.recompose_qa_pause", lambda cached, *args: cached)
    monkeypatch.setattr("app.engine.compose_response_wait", lambda cached, *args: cached)
    items = [QuestionItem(id=f"q{i}", question="AI?", answer="It helps.") for i in range(2)]
    requests, responses = queue.Queue(), queue.Queue()
    requests.put({"job_id": "formal", "items": [item.model_dump() for item in items], "edition": "trial",
                  "settings": GenerationSettings().model_dump(), "force": True, "force_item_ids": ["q0"],
                  "work_dirs": {item.id: str(tmp_path / item.id) for item in items}})
    requests.put(None)
    worker_main(requests, responses, threading.Event(), {})
    assert synthesized == ["q0"] and read == ["q1"]


def test_preview_api_auth_media_and_edit_activation_migration_exclusion(tmp_path, monkeypatch):
    monkeypatch.setattr("app.service.mp.get_context", lambda _: LocalContext())
    token = "preview-api-test-token-0123456789"
    app = create_app(data_dir=tmp_path, token=token, model_config=CONFIG, edition="trial")
    service, store = app.state.service, app.state.store
    monkeypatch.setattr(service, "_ensure_worker", lambda: None)
    with TestClient(app) as client:
        headers = {"X-App-Token": token}
        p = store.create("API", "Q: What is AI?\nA: AI is useful.")
        endpoint = f'/api/projects/{p["id"]}/pronunciation-previews'
        assert client.post(endpoint, json=payload(p)).status_code == 403
        value = client.post(endpoint, headers=headers, json=payload(p)).json()
        request = service.requests.get(timeout=1)
        assert client.put(f'/api/projects/{p["id"]}', headers=headers, json={"name": "No"}).status_code == 409
        assert client.post('/api/migration/import', headers=headers, json={"source": str(tmp_path)}).status_code == 409
        Path(request["path"]).write_bytes(b"RIFF" + b"x" * 100)
        service.responses.put({"job_id": value["id"], "event": "preview_done"})
        until(lambda: not service.is_busy)
        audio_url = endpoint + '/' + value["id"] + '/audio'
        assert client.get(audio_url).status_code == 403
        assert client.get(audio_url + '?token=' + token).status_code == 200
        assert client.get(audio_url).status_code == 200
        # A media cookie grants no access to status or mutating JSON routes.
        assert client.get(endpoint + '/' + value["id"]).status_code == 403
        assert client.delete(endpoint + '/' + value["id"], headers=headers).json()["status"] == "cancelled"
        assert client.get(audio_url, headers=headers).status_code == 404
