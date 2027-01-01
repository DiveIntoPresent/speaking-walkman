"""Response waits are presentation-only, bounded, and shared by every export."""
from copy import deepcopy
from pathlib import Path
import queue
import shutil
import threading
import uuid

import numpy as np
import pytest
from pydantic import ValidationError
import soundfile as sf

from app.audio import RATE, decode_audio, read_wav, write_wav
from app.domain import GenerationSettings, QuestionItem, unanswered_wait_seconds
from app.engine import (Cancelled, _io_path, _legacy_render_signature, cache_key,
                        compose_response_wait, record_matches, render_signature,
                        speech_record_matches, synthesis_signature, worker_main)
from app.exporter import export_project
from app.paths import atomic_json, file_sha, read_json
from test_engine import mock_engine


def settings(**values):
    return GenerationSettings(unanswered_pause_seconds=values)


@pytest.mark.parametrize("part,key", [(1, "part1"), (2, "part2"), (3, "part3"), (None, "unclassified")])
def test_wait_uses_explicit_part_and_answer_content(part, key):
    item = QuestionItem(id="q", part=part, question="Part 2: Describe a journey.", answer="")
    values = {"part1": 11, "part2": 22, "part3": 33, "unclassified": 44}
    assert unanswered_wait_seconds(item, settings(**values)) == values[key]
    assert unanswered_wait_seconds(item.model_copy(update={"answer": "I enjoyed it."}), settings(**values)) == 0
    assert unanswered_wait_seconds(item, GenerationSettings()) == 0


@pytest.mark.parametrize("value", [-1, 601, 1.0, 1.5, "3", True, None])
def test_wait_settings_reject_non_integer_and_out_of_range_values(value):
    with pytest.raises(ValidationError):
        settings(part2=value)


def test_wait_settings_accept_boundaries_and_reject_unknown_keys():
    assert settings(part1=0, part2=600).model_dump()["unanswered_pause_seconds"] == {
        "part1": 0, "part2": 600, "part3": 0, "unclassified": 0}
    with pytest.raises(ValidationError):
        settings(part4=3)


def test_wait_changes_never_change_speech_keys_or_input_signatures():
    item = QuestionItem(id="q", part=1, question="What do you enjoy?", answer="")
    config = {"sha256": "model", "voices_sha256": "voices"}
    original = GenerationSettings()
    changed = settings(part1=3, part2=4, part3=5, unclassified=6)
    assert cache_key(item, original, config) == cache_key(item, changed, config)
    assert synthesis_signature(item, original) == synthesis_signature(item, changed)
    moved = item.model_copy(update={"part": None, "topic": "Different"})
    assert cache_key(item, changed, config) == cache_key(moved, changed, config)
    answered = item.model_copy(update={"answer": "I enjoy walking."})
    assert cache_key(answered, original, config) == cache_key(answered, changed, config)
    assert synthesis_signature(answered, original) == synthesis_signature(answered, changed)


def test_part_wait_recomposition_preserves_source_and_unaffected_render(tmp_path):
    engine, spoken = mock_engine()
    item = QuestionItem(id="q", part=1, question="Describe a journey.",
                        cues=["Where you went", "What you did"], answer="")
    directory = tmp_path / "cache"
    zero = engine.synthesize_item(item, GenerationSettings(), directory)
    source = Path(zero["track_path"])
    source_bytes, source_mtime = source.read_bytes(), source.stat().st_mtime_ns
    base_record_bytes = (directory / "record.json").read_bytes()
    base = read_json(directory / "record.json")
    count = len(spoken)
    first = compose_response_wait(base, item, settings(part1=2, part2=3), directory)
    assert first["duration_frames"] == first["question_frames"] + 2 * RATE
    assert first["answer_frames"] == 0 and first["response_wait_frames"] == 2 * RATE
    assert first["segments"] == zero["segments"]
    assert np.array_equal(read_wav(Path(first["track_path"]))[:zero["duration_frames"]], read_wav(source))
    assert not np.count_nonzero(read_wav(Path(first["track_path"]))[zero["duration_frames"]:])
    assert record_matches(first, item, settings(part1=2))
    assert speech_record_matches(first, item, settings(part1=9))
    assert not record_matches(first, item, settings(part1=9))
    first_path = Path(first["track_path"])
    first_mtime = first_path.stat().st_mtime_ns
    reused = compose_response_wait(base, item, settings(part1=2, part2=600), directory)
    assert reused["track_path"] == first["track_path"] and first_path.stat().st_mtime_ns == first_mtime
    moved = item.model_copy(update={"part": None, "topic": "Unclassified"})
    third = compose_response_wait(base, moved, settings(unclassified=5), directory)
    assert third["response_wait_frames"] == 5 * RATE and third["part"] is None
    assert third["topic"] == "Unclassified"
    restored = compose_response_wait(third, moved, GenerationSettings(), directory)
    assert restored["track_path"] == str(source) and restored["duration_frames"] == zero["duration_frames"]
    assert restored["signal"]["frames"] == zero["duration_frames"]
    assert source.read_bytes() == source_bytes and source.stat().st_mtime_ns == source_mtime
    assert (directory / "record.json").read_bytes() == base_record_bytes
    assert len(spoken) == count


def test_worker_reuses_tts_and_refreshes_part_metadata_when_only_wait_changes(tmp_path, monkeypatch):
    engine, spoken = mock_engine()
    monkeypatch.setattr("app.engine.SpeechEngine", lambda config: engine)
    item = QuestionItem(id="q", part=1, topic="Original", question="Are you ready?", answer="")
    requests, responses = queue.Queue(), queue.Queue()
    for number, (current, current_settings) in enumerate([
            (item, GenerationSettings()), (item, settings(part1=2)),
            (item.model_copy(update={"part": 2, "topic": "Moved"}), settings(part2=3)),
            (item, GenerationSettings())]):
        requests.put({"job_id": str(number), "items": [current.model_dump()],
                      "settings": current_settings.model_dump(), "edition": "full",
                      "work_dirs": {"q": str(tmp_path / "cache")}})
    requests.put(None)
    worker_main(requests, responses, threading.Event(), {})
    events = list(responses.queue)
    assert not [event for event in events if event["event"] == "failed"]
    records = [event for event in events if event["event"] == "record"]
    assert [event["cached"] for event in records] == [False, True, True, True]
    assert [event["record"]["response_wait_frames"] for event in records] == [0, 2 * RATE, 3 * RATE, 0]
    assert records[2]["record"]["part"] == 2 and records[2]["record"]["topic"] == "Moved"
    assert records[0]["record"]["track_path"] == records[-1]["record"]["track_path"]
    assert len(spoken) == 1


def test_streamed_wait_can_cancel_without_damaging_source(tmp_path, monkeypatch):
    engine, _ = mock_engine()
    item = QuestionItem(id="q", question="Ready?", answer="")
    original = engine.synthesize_item(item, GenerationSettings(), tmp_path / "cache")
    source = Path(original["track_path"])
    before = file_sha(source)
    allocations = []
    old_zeros = np.zeros
    def bounded_zeros(size, *args, **kwargs):
        allocations.append(size)
        assert size <= 65536
        return old_zeros(size, *args, **kwargs)
    monkeypatch.setattr(np, "zeros", bounded_zeros)
    class CancelAfterBlocks:
        calls = 0
        def is_set(self):
            self.calls += 1
            return self.calls > 4
    with pytest.raises(Cancelled):
        compose_response_wait(original, item, settings(unclassified=600), cancel=CancelAfterBlocks())
    assert allocations and file_sha(source) == before
    assert not list(tmp_path.rglob("*.tmp"))
    assert not list(source.parent.parent.glob("r-*/record.json"))


def test_flat_render_path_handles_real_chinese_windows_cache_depth_and_legacy_nested_cache():
    # Keep the normal speech-cache directory close to the exact frozen smoke's
    # 196 characters. This is an actual file-system regression, not an OS mock.
    project = Path(__file__).resolve().parents[1]
    run = project / "artifacts" / "path-regression" / uuid.uuid4().hex[:8]
    root = run / "中文路径 有空格"
    stem = root / "data" / "projects" / ("p" * 32) / "cache"
    padding = max(1, 196 - len(str(stem / ("s" * 64))) - 1)
    directory = root / ("测" * padding) / "data" / "projects" / ("p" * 32) / "cache" / ("s" * 64)
    assert 190 <= len(str(directory)) <= 205
    engine, spoken = mock_engine()
    item = QuestionItem(id="long-path", part=1, question="Ready?", answer="")
    try:
        base = engine.synthesize_item(item, GenerationSettings(), directory)
        source = Path(base["track_path"])
        before_hash, before_mtime = file_sha(source), source.stat().st_mtime_ns
        waited = compose_response_wait(base, item, settings(part1=1), directory)
        derived = Path(waited["track_path"])
        assert derived.parent.parent == directory.parent
        assert derived.parent.name == "r-" + waited["render_signature"]
        assert len(str(derived.parent)) == len(str(directory)) + 2
        assert len(str(derived.parent / "t12345678.tmp")) < 260
        assert file_sha(derived) == waited["audio_sha256"]
        assert sf.info(str(derived)).frames == base["duration_frames"] + RATE
        export_project(run / "export", "中文长路径", [waited])

        # Recreate the previous nested layout beyond MAX_PATH. The composer
        # must read it without a system policy change, keep it intact, and copy
        # the validated bytes to the short sibling layout for every consumer.
        old_signature = _legacy_render_signature(waited)
        legacy = directory / "renders" / old_signature
        assert len(str(legacy / "record.json")) > 260
        _io_path(legacy).mkdir(parents=True, exist_ok=True)
        legacy_audio = _io_path(legacy / "track.wav")
        shutil.copyfile(_io_path(derived), legacy_audio)
        legacy_record = {**waited, "track_path": str(legacy / "track.wav"), "render_signature": old_signature}
        atomic_json(_io_path(legacy / "record.json"), legacy_record)
        legacy_mtime = legacy_audio.stat().st_mtime_ns
        _io_path(derived).unlink()
        _io_path(derived.parent / "record.json").unlink()
        recovered = compose_response_wait(base, item, settings(part1=1), directory)
        assert recovered["track_path"] == str(derived)
        assert recovered["render_signature"] == render_signature(recovered)
        assert file_sha(derived) == legacy_record["audio_sha256"]
        assert legacy_audio.stat().st_mtime_ns == legacy_mtime
        assert _io_path(legacy / "record.json").is_file()
        assert file_sha(source) == before_hash and source.stat().st_mtime_ns == before_mtime
        assert len(spoken) == 1
    finally:
        # Remove this test's own tree with extended I/O, never touch other runs.
        if _io_path(run).exists():
            assert run.resolve().is_relative_to((project / "artifacts" / "path-regression").resolve())
            shutil.rmtree(_io_path(run))


def test_identical_questions_with_different_ids_keep_independent_render_files_and_mtimes(tmp_path):
    engine, _ = mock_engine()
    records = []
    for item_id in ("first", "second"):
        item = QuestionItem(id=item_id, part=1, question="Ready?", answer="")
        directory = tmp_path / "cache" / item_id
        base = engine.synthesize_item(item, GenerationSettings(), directory)
        if records:
            # libsndfile writes a wall-clock timestamp into FLOAT WAV's PEAK
            # chunk. Identical generated PCM can therefore have different file
            # hashes across a second boundary. This regression intentionally
            # needs identical *bytes* for different item IDs, so construct that
            # fixture explicitly before testing independent render identities.
            first_source = Path(records[0][1]["track_path"])
            second_source = Path(base["track_path"])
            assert np.array_equal(read_wav(first_source), read_wav(second_source))
            shutil.copyfile(first_source, second_source)
            base["audio_sha256"] = file_sha(second_source)
            base["speech_audio_sha256"] = base["audio_sha256"]
            base["render_signature"] = render_signature(base)
            atomic_json(directory / "record.json", base)
        records.append((item, base, compose_response_wait(base, item, settings(part1=1), directory)))
    assert records[0][1]["audio_sha256"] == records[1][1]["audio_sha256"]
    first, second = (Path(row[2]["track_path"]) for row in records)
    assert first != second and first.parent.parent == second.parent.parent
    first_mtime, second_mtime = first.stat().st_mtime_ns, second.stat().st_mtime_ns
    for item, base, rendered in records:
        directory = Path(base["track_path"]).parent
        reused = compose_response_wait(base, item, settings(part1=1), directory)
        assert reused["track_path"] == rendered["track_path"]
        assert read_json(Path(reused["track_path"]).parent / "record.json")["id"] == item.id
    assert first.stat().st_mtime_ns == first_mtime and second.stat().st_mtime_ns == second_mtime


def test_old_render_signature_can_be_inherited_and_exported_without_resynthesis(tmp_path):
    engine, spoken = mock_engine()
    item = QuestionItem(id="legacy", part=1, question="Ready?", answer="")
    record = engine.synthesize_item(item, settings(part1=1), tmp_path / "speech")
    record["render_signature"] = _legacy_render_signature(record)
    assert record_matches(record, item, settings(part1=1))
    result = export_project(tmp_path / "export", "旧等待录音", [record])
    assert result["total_frames"] == record["duration_frames"]
    assert result["tracks"][0]["render_signature"] == record["render_signature"]
    assert len(spoken) == 1


def test_export_uses_wait_in_each_track_and_omits_only_redundant_intertrack_gap(tmp_path):
    engine, _ = mock_engine()
    items = [QuestionItem(id="wait", part=1, question="Ready?", answer=""),
             QuestionItem(id="zero", part=2, question="Why?", answer=""),
             QuestionItem(id="qa", part=1, question="Where?", answer="Here."),
             QuestionItem(id="last", part=3, question="How?", answer="")]
    values = settings(part1=2, part3=3)
    records = [engine.synthesize_item(item, values, tmp_path / item.id) for item in items]
    result = export_project(tmp_path / "exports", "Practice", records)
    assert result["total_frames"] == sum(record["duration_frames"] for record in records) + 2 * RATE
    assert result["tracks"][1]["start_frame"] == records[0]["duration_frames"]
    assert result["tracks"][2]["start_frame"] == sum(r["duration_frames"] for r in records[:2]) + RATE
    assert result["tracks"][3]["start_frame"] == sum(r["duration_frames"] for r in records[:3]) + 2 * RATE
    assert [track["response_wait_frames"] for track in result["tracks"]] == [2 * RATE, 0, 0, 3 * RATE]
    assert all(track["render_signature"] for track in result["tracks"])
    output = tmp_path / "exports"
    assert len(decode_audio(output / result["full_mp3"])) == result["total_frames"]
    for track, record in zip(result["tracks"], records):
        assert len(decode_audio(output / track["mp3"])) == record["duration_frames"]
    lrc = (output / result["tracks"][0]["lrc"]).read_text("utf-8")
    assert "[00:00.30]\n" in lrc
    assert "wait" not in lrc.lower()
    assert result["tracks"][-1]["duration_frames"] == records[-1]["question_frames"] + 3 * RATE


def test_qa_audio_ignores_all_unanswered_waits_and_legacy_zero_still_exports(tmp_path):
    engine, spoken = mock_engine()
    item = QuestionItem(id="qa", part=2, question="Ready?", answer="Yes.")
    record = engine.synthesize_item(item, settings(part2=600), tmp_path / "qa")
    assert record["response_wait_frames"] == 0
    assert record["duration_frames"] == record["question_frames"] + RATE + record["answer_frames"]
    legacy = {key: value for key, value in record.items() if key not in {
        "response_wait_frames", "render_signature", "speech_track_path", "speech_audio_sha256", "speech_signal"}}
    assert record_matches(legacy, item, settings(part2=600))
    export_project(tmp_path / "legacy", "Legacy", [legacy])
    assert len(spoken) == 2


@pytest.mark.parametrize("change", ["frames", "float", "bool", "negative", "range", "fraction", "signature", "tail"])
def test_invalid_wait_metadata_or_non_silent_tail_cannot_be_exported(tmp_path, change):
    engine, _ = mock_engine()
    item = QuestionItem(id="q", part=1, question="Ready?", answer="")
    record = deepcopy(engine.synthesize_item(item, settings(part1=1), tmp_path / "cache"))
    if change == "frames":
        record["duration_frames"] += 1
    elif change == "signature":
        record["render_signature"] = "changed"
    elif change == "tail":
        path = Path(record["track_path"])
        with sf.SoundFile(str(path), mode="r+") as audio:
            audio.seek(record["question_frames"] + 10)
            audio.write(np.array([.1], dtype=np.float32))
        record["audio_sha256"] = file_sha(path)
    else:
        record["response_wait_frames"] = {"float": float(RATE), "bool": True,
            "negative": -RATE, "range": RATE * 601, "fraction": 1}[change]
    with pytest.raises(ValueError):
        export_project(tmp_path / "invalid", "Invalid", [record])
