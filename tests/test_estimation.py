import json
import pytest
from app.estimation import JobEstimate, TimingHistory, history_key


class Clock:
    value = 0.
    def __call__(self):
        return self.value
    def advance(self, seconds):
        self.value += seconds


def setup(tmp_path):
    clock = Clock()
    history = TimingHistory(tmp_path / "timings.json", "same-machine-model-runtime-threads")
    estimator = JobEstimate({"q": {"characters": 1000}}, history, clock=clock, export_characters=1000)
    estimator.stage("speech")
    return estimator, history, clock


def test_initially_unknown_then_three_successes_enable_speech_only_eta(tmp_path):
    estimator, history, clock = setup(tmp_path)
    assert estimator.snapshot()["remaining_seconds"] is None
    for _ in range(2):
        estimator.segment_end("q", True, 100, 2, 24000)
    assert estimator.snapshot()["remaining_seconds"] is None
    estimator.segment_end("q", False, 100, 200, 24000)
    assert estimator.snapshot()["remaining_seconds"] is None
    estimator.segment_end("q", True, 100, 2, 24000)
    result = estimator.snapshot()
    assert result["scope"] == "speech" and not result["includes_export"]
    assert result["remaining_seconds"] == 16 and result["estimated_finish_at"]
    estimator.segment_start("q", 100)
    clock.advance(1)
    assert estimator.snapshot()["remaining_seconds"] < result["remaining_seconds"]


@pytest.mark.parametrize("status", ["cancelling", "cancelled", "failed", "interrupted"])
def test_terminal_and_cancelling_states_never_count_down(tmp_path, status):
    estimator, _, clock = setup(tmp_path)
    for _ in range(3):
        estimator.segment_end("q", True, 100, 2, 24000)
    clock.advance(5)
    estimator.stop(status)
    value = estimator.snapshot()
    clock.advance(100)
    assert value == estimator.snapshot()
    assert value["estimated_finish_at"] is None and value["remaining_seconds"] is None


def test_cache_completion_is_not_a_measurement(tmp_path):
    estimator, history, _ = setup(tmp_path)
    estimator.item_complete("q")
    assert estimator.snapshot()["samples"] == 0 and history.values == {}
    assert estimator.snapshot()["remaining_seconds"] is None


def test_export_uses_real_progress_and_history_enables_total_eta(tmp_path):
    estimator, history, clock = setup(tmp_path)
    estimator.export_begin(240000, 264000, 100000)
    estimator.export_progress("export_tracks", 0, 480000)
    clock.advance(4)
    estimator.export_progress("export_tracks", 240000, 480000)
    value = estimator.snapshot()
    assert value["scope"] == "phase" and value["remaining_seconds"] == 5
    for phase, total in [("export_validate", 240000), ("export_tracks", 480000),
                         ("export_full", 528000), ("zip", 100000)]:
        estimator.export_progress(phase, 0, total)
        clock.advance(2)
        estimator.export_progress(phase, total, total)
    estimator.stop("completed")
    assert estimator.snapshot()["status"] == "completed" and estimator.snapshot()["remaining_seconds"] == 0
    another = JobEstimate({"q": {"characters": 1000}}, history, clock=clock, export_characters=1000)
    another.stage("speech")
    for _ in range(3):
        another.segment_end("q", True, 100, 2, 24000)
    assert another.snapshot()["scope"] == "total"


def test_history_has_only_aggregates_and_rejects_different_context(tmp_path):
    estimator, history, _ = setup(tmp_path)
    estimator.segment_end("q", True, 100, 2, 24000)
    history.save()
    raw = json.loads(history.path.read_text("utf-8"))
    assert set(raw) == {"schema", "key", "aggregates"}
    assert set(raw["aggregates"]["speech"]) == {"units", "seconds", "samples", "frames"}
    assert TimingHistory(history.path, "other-model").values == {}
    assert TimingHistory(history.path, history.key).values == history.values
    a = history_key({"sha256": "a"}, {"threads": 4})
    assert a != history_key({"sha256": "b"}, {"threads": 4})
    assert a != history_key({"sha256": "a"}, {"threads": 8})


def test_history_write_failure_does_not_fail_task(tmp_path, monkeypatch):
    estimator, history, _ = setup(tmp_path)
    monkeypatch.setattr("app.estimation.atomic_json", lambda *args: (_ for _ in ()).throw(OSError("Read-only")))
    estimator.stop("completed")
    assert estimator.snapshot()["status"] == "completed"
