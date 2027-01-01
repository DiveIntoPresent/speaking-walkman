"""CPU service/ETA integration. Mock workers only; no model or benchmark."""
import queue
import threading
import time
from types import SimpleNamespace
import pytest
from app.domain import GenerationSettings, QuestionItem, effective_settings
from app.engine import model_signature, synthesis_signature
from app.service import JobService, SEGMENT_TIMEOUT_SECONDS
from app.store import InvalidContent, ProjectStore

CONFIG = {"id": "fp32-test", "sha256": "fp32-hash", "voices_sha256": "voice-hash"}
TEXT = "Q: What do you enjoy?\nA: I enjoy reading.\n\nQ: Describe a trip.\nA:\n\nQ: Why travel?\nA: To relax."


class LocalQueue(queue.Queue):
    def cancel_join_thread(self):
        pass
    def close(self):
        pass


class LocalContext:
    Queue = LocalQueue
    Event = threading.Event
    def Process(self, *args, **kwargs):
        pytest.fail("Tests must not spawn models")


@pytest.fixture
def make_service(tmp_path, monkeypatch):
    monkeypatch.setattr("app.service.mp.get_context", lambda _: LocalContext())
    services = []
    def create(edition="trial", text=TEXT, compute=None):
        store = ProjectStore(tmp_path / str(len(services)), edition)
        service = JobService(store, CONFIG, compute_manager=compute)
        monkeypatch.setattr(service, "_ensure_worker", lambda: None)
        services.append(service)
        return store, service, store.create("Integration test", text)
    yield create
    for service in services:
        service.worker = None
        service.close()


def until(predicate):
    end = time.monotonic() + 4
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.01)
    assert predicate()


def send(service, job, event, **values):
    service.responses.put({"event": event, "job_id": job["id"], "attempt_id": 0, **values})


def record_for(raw, old=False):
    item = QuestionItem.model_validate(raw)
    settings = GenerationSettings()
    mode = effective_settings(item, settings).mode
    return {"id": item.id, "topic": item.topic, "part": item.part, "mode": mode,
            "question": item.question, "cues": item.cues, "answer": item.answer if mode == "qa" else "",
            "input_signature": synthesis_signature(item, settings), "model_signature": "old" if old else model_signature(CONFIG),
            "duration_frames": 48000}


def test_old_compute_argument_is_never_called_and_dispatch_is_cpu(make_service):
    class Forbidden:
        def __getattr__(self, name):
            pytest.fail("Removed compute manager was called: " + name)
    store, service, project = make_service(compute=Forbidden())
    assert service.compute_status()["mode"] == "cpu"
    job = service.start(project["id"])
    assert service.requests.get(timeout=1)["execution_profile"]["provider"] == "CPUExecutionProvider"
    assert job["estimate"]["status"] == "estimating"
    assert not hasattr(service, "start_benchmark")


def test_actual_successes_update_eta_and_cancellation_stops_it(make_service):
    store, service, project = make_service()
    job = service.start(project["id"])
    sid = project["items"][0]["id"]
    for index in range(3):
        send(service, job, "segment_start", stage="inference", item_id=sid, characters=5)
        send(service, job, "segment_end", stage="inference", item_id=sid, characters=5,
             words=1, frames=24000, elapsed_seconds=2, success=True)
    until(lambda: store.load(project["id"])["job"]["estimate"]["samples"] == 3)
    value = service.refresh_estimate(store.load(project["id"]))["job"]["estimate"]
    assert value["scope"] == "speech" and value["estimated_finish_at"]
    service.cancel(project["id"])
    send(service, job, "progress", item_id=sid, done=0, kind="answer", segment=1, segments=1)
    send(service, job, "segment_end", stage="inference", item_id=sid, characters=5,
         frames=24000, elapsed_seconds=2, success=True)
    send(service, job, "cancelled")
    until(lambda: service.active is None)
    final = store.load(project["id"])["job"]
    assert final["status"] == "cancelled" and final["estimate"]["samples"] == 3
    assert final["estimate"]["remaining_seconds"] is None


def test_cache_plan_has_no_tts_work_and_no_old_duration_samples(make_service, monkeypatch):
    store, service, project = make_service()
    monkeypatch.setattr("app.engine.read_speech_cache", lambda *args, **kwargs: {"generation_seconds": 99999})
    job = service.start(project["id"])
    assert service.estimator.remaining == {}
    assert job["estimate"]["samples"] == 0 and service.history.values == {}


@pytest.mark.parametrize("cancel", [False, True])
def test_timeout_stops_worker_without_retry_and_cancel_wins(make_service, monkeypatch, cancel):
    store, service, project = make_service()
    service.start(project["id"])
    service.requests.get(timeout=1)
    stopped = []
    monkeypatch.setattr(service, "_stop_worker", lambda: stopped.append(True))
    with service.lock:
        service._segment_started = time.monotonic() - SEGMENT_TIMEOUT_SECONDS - 1
        if cancel:
            service.cancel_event.set()
        service._check_worker_health()
    assert stopped == [True] and service.requests.empty()
    assert store.load(project["id"])["job"]["status"] == ("cancelled" if cancel else "failed")


def test_failed_worker_termination_keeps_monitor_alive(make_service, monkeypatch):
    store, service, project = make_service()
    service.start(project["id"])
    service.requests.get(timeout=1)
    def cannot_stop():
        raise RuntimeError("Unable to terminate")
    monkeypatch.setattr(service, "_stop_worker", cannot_stop)
    service._segment_started = time.monotonic() - SEGMENT_TIMEOUT_SECONDS - 1
    until(lambda: service.active is None)
    assert service.monitor.is_alive() and service.requests.empty()
    assert store.load(project["id"])["job"]["status"] == "failed"


def test_old_model_expansion_requires_exact_confirmation(make_service):
    store, service, project = make_service()
    ids = [row["id"] for row in project["items"]]
    project["records"] = {row["id"]: record_for(row, old=True) for row in project["items"]}
    project["last_selection"] = ids
    store.save(project)
    preview = service.preview(project["id"], [ids[1]], force=True)
    assert preview["requires_confirmation"] and preview["generate_count"] == 3
    with pytest.raises(ValueError):
        service.start(project["id"], [ids[1]], force=True)
    job = service.start(project["id"], [ids[1]], force=True, expected_revision=preview["revision"], confirm_regeneration=True)
    assert job["item_ids"] == ids and job["export_item_ids"] == ids


@pytest.mark.parametrize("field", ["question", "answer", "replacement"])
def test_trial_limits_still_apply_before_dispatch(make_service, field):
    store, service, project = make_service()
    if field == "replacement":
        project["items"][0]["pronunciations"] = {"reading": "word " * 301}
    else:
        project["items"][0][field] = "word " * (121 if field == "question" else 301)
    store.save(project)
    with pytest.raises(InvalidContent):
        service.start(project["id"], [project["items"][0]["id"]])
    assert service.active is None and service.requests.empty()


def test_edition_is_rechecked_on_export_after_change(make_service, monkeypatch):
    store, service, project = make_service(edition="full", text=TEXT + "\nQ: Fourth?\nA: Yes.")
    job = service.start(project["id"])
    current = store.load(project["id"])
    current["job"]["records"] = {raw["id"]: record_for(raw) for raw in current["items"]}
    store.save(current)
    store.edition = "trial"
    monkeypatch.setattr("app.exporter.export_project", lambda *a, **k: pytest.fail("Edition bypass"))
    service._export_safe(project["id"], job["id"])
    assert store.load(project["id"])["job"]["status"] == "failed"


def test_reopened_interrupted_project_has_no_live_estimate(make_service):
    store, service, project = make_service()
    project["job"].update(status="interrupted", estimate={"status": "estimated", "remaining_seconds": 10,
                                                      "estimated_finish_at": "old", "elapsed_seconds": 2})
    assert service.refresh_estimate(project)["job"]["estimate"]["estimated_finish_at"] is None
