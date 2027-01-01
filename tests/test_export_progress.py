"""Progress describes real encoded/validated frames, never fake model work."""
import pytest
from app.engine import Cancelled
from app.exporter import export_project
from app.audio import RATE
from test_audio_export import record


def test_export_progress_counts_validation_encode_and_decode_exactly(tmp_path):
    records = [record(tmp_path, "one"), record(tmp_path, "two")]
    events = []
    result = export_project(tmp_path / "out", "Progress", records, progress=events.append)
    total = sum(row["duration_frames"] for row in records)
    expected = {"export_validate": total, "export_tracks": 2 * total, "export_full": 2 * (total + RATE)}
    for stage, frames in expected.items():
        rows = [event for event in events if event["stage"] == stage]
        assert rows[0]["done"] == 0 and rows[-1]["done"] == frames
        assert all(row["unit"] == "frames" and row["total"] == frames for row in rows)
        assert [row["done"] for row in rows] == sorted(row["done"] for row in rows)
    assert result["embedded_subtitles"]["verified"]


def test_validation_cancel_does_not_become_generic_audio_error(tmp_path):
    row = record(tmp_path)
    seen = []
    def progress(value):
        seen.append(value)
    calls = 0
    def cancel():
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise Cancelled()
    with pytest.raises(Cancelled):
        export_project(tmp_path / "out", "Cancelled", [row], check_cancel=cancel, progress=progress)
    assert not any(value["done"] == value["total"] for value in seen)


def test_invalid_audio_does_not_report_finished_validation(tmp_path):
    row = record(tmp_path)
    row["duration_frames"] += 1
    events = []
    with pytest.raises(ValueError):
        export_project(tmp_path / "out", "Invalid", [row], progress=events.append)
    assert not any(value["done"] == value["total"] for value in events)
