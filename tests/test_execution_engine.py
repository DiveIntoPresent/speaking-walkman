"""CPU-only execution and actual-work timing; no model inference."""
import queue
import sys
import threading
from types import SimpleNamespace
import numpy as np
import pytest
from app.domain import GenerationSettings, QuestionItem
from app.engine import SpeechEngine, cache_key, model_signature, speech_work, worker_main
from app.estimation import cpu_profile
from test_engine import mock_engine

CONFIG = {"model_path": "unused.onnx", "voices_path": "unused.bin", "models_dir": ".",
          "sha256": "model-sha", "voices_sha256": "voices-sha"}


@pytest.mark.parametrize("physical,logical,expected", [(16, 32, 8), (8, 16, 7), (6, 12, 5), (4, 8, 3), (2, 4, 2),
                                                       (None, 16, 4), (None, 2, 2), (None, None, 1)])
def test_fixed_cpu_threads(monkeypatch, physical, logical, expected):
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(cpu_count=lambda logical: physical))
    monkeypatch.setattr("app.estimation.os.cpu_count", lambda: logical)
    assert cpu_profile()["threads"] == expected


def test_only_cpu_session_even_with_legacy_gpu_choice(monkeypatch):
    seen = {}
    class Session:
        def __init__(self, path, sess_options, providers):
            seen.update(options=sess_options, providers=providers)
    class Kokoro:
        @staticmethod
        def from_session(session, voices, **kwargs):
            seen.update(session=session, vocab=kwargs["vocab_config"])
            return SimpleNamespace(create=lambda *a, **k: (np.ones(24000, np.float32), 24000))
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(SessionOptions=SimpleNamespace, InferenceSession=Session))
    monkeypatch.setitem(sys.modules, "kokoro_onnx", SimpleNamespace(Kokoro=Kokoro))
    monkeypatch.setitem(sys.modules, "kokoro_onnx.config", SimpleNamespace(EspeakConfig=SimpleNamespace))
    monkeypatch.setattr("app.engine.ascii_espeak_data", lambda: ("dictionary", "library"))
    engine = SpeechEngine(CONFIG, execution={"provider": "DmlExecutionProvider", "threads": 1})
    assert seen["providers"] == ["CPUExecutionProvider"]
    assert seen["options"].intra_op_num_threads == cpu_profile()["threads"]
    assert seen["vocab"] is None and engine.session is seen["session"]


def run_request(tmp_path, monkeypatch, *, cancel=None, cached=False, fail=None):
    item = QuestionItem(id="q", question="Where is Qingpu?", answer="It is in Shanghai.",
                        pronunciations={"Qingpu": "Ching poo"})
    engine, spoken = mock_engine()
    engine.signature = model_signature(CONFIG)
    if cached:
        engine.synthesize_item(item, GenerationSettings(), tmp_path / "q")
    calls = []
    def build(*args, **kwargs):
        calls.append(True)
        if cached:
            pytest.fail("Cache reuse cannot load a model")
        if fail:
            raise fail
        return engine
    monkeypatch.setattr("app.engine.SpeechEngine", build)
    incoming, outgoing = queue.Queue(), queue.Queue()
    incoming.put({"job_id": "job", "attempt_id": 4, "execution_profile": {"provider": "DmlExecutionProvider"},
                  "items": [item.model_dump()], "settings": GenerationSettings().model_dump(),
                  "work_dirs": {"q": str(tmp_path / "q")}, "edition": "trial"})
    incoming.put(None)
    worker_main(incoming, outgoing, cancel or threading.Event(), CONFIG)
    return list(outgoing.queue), calls, item, spoken


def test_successful_segments_have_actual_work_measurements(monkeypatch, tmp_path):
    events, calls, item, spoken = run_request(tmp_path, monkeypatch)
    ends = [e for e in events if e["event"] == "segment_end" and e["stage"] == "inference"]
    assert len(calls) == 1 and len(ends) == len(spoken)
    assert all(e["success"] and e["elapsed_seconds"] > 0 and e["frames"] == 7200 for e in ends)
    assert sum(e["characters"] for e in ends) == speech_work(item, GenerationSettings())["characters"]
    assert sum(e["words"] for e in ends) == speech_work(item, GenerationSettings())["words"]
    assert all(e["attempt_id"] == 4 for e in events)
    assert events[-1]["execution_profile"]["provider"] == "CPUExecutionProvider"


def test_cached_records_have_no_load_or_success_measurements(monkeypatch, tmp_path):
    events, calls, _, _ = run_request(tmp_path, monkeypatch, cached=True)
    assert not calls
    assert not [e for e in events if e["event"] in {"loading", "segment_start", "segment_end"}]
    assert events[-1]["generated_count"] == 0
    assert next(e for e in events if e["event"] == "record")["cached"]


def test_failed_segment_does_not_become_speed_sample(tmp_path):
    engine, _ = mock_engine()
    def broken(*args):
        raise ValueError("Bad text")
    engine.create = broken
    events = []
    engine.segment_lifecycle = lambda event, **kwargs: events.append({"event": event, **kwargs})
    with pytest.raises(ValueError):
        engine.synthesize_item(QuestionItem(id="q", question="Ready?", answer="Yes."), GenerationSettings(), tmp_path)
    assert events[-1]["event"] == "segment_end"
    assert events[-1]["success"] is False and events[-1]["frames"] == 0


def test_cpu_error_is_not_retried_and_pre_cancel_wins(monkeypatch, tmp_path):
    events, calls, _, _ = run_request(tmp_path, monkeypatch, fail=OSError("Disk full"))
    assert len(calls) == 1 and events[-1]["error_type"] == "OSError"
    flag = threading.Event()
    flag.set()
    events, calls, _, _ = run_request(tmp_path, monkeypatch, cancel=flag)
    assert not calls and events[-1]["event"] == "cancelled"


def test_device_metadata_does_not_change_existing_cache_keys():
    item = QuestionItem(id="q", question="Why?", answer="It helps.")
    changed = {**CONFIG, "runtime_version": "cpu-only", "execution_profile": cpu_profile()}
    assert model_signature(CONFIG) == model_signature(changed)
    assert cache_key(item, GenerationSettings(), CONFIG) == cache_key(item, GenerationSettings(), changed)
