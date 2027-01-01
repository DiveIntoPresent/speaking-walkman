"""QA pauses recompose immutable speech caches without another TTS session."""
from pathlib import Path
import queue
import threading

import numpy as np
import pytest

from app.audio import RATE, read_wav
from app.domain import GenerationSettings, QuestionItem
from app.engine import (Cancelled, cache_key, compose_response_wait, model_signature,
                        read_speech_cache, recompose_qa_pause, record_matches, worker_main)
from app.exporter import export_project
from app.paths import atomic_json, read_json
from test_engine import mock_engine


CONFIG = {"sha256": "same-fp32", "voices_sha256": "same-voices"}


def prepare(tmp_path, pause=1):
    item = QuestionItem(id="q", part=2, topic="Travel", question="Describe a trip to Qingpu.",
                        cues=["Who you travelled with", "What you did"],
                        answer="I travelled with friends. We enjoyed walking.")
    settings = GenerationSettings(pause_seconds=pause)
    engine, spoken = mock_engine()
    engine.signature = model_signature(CONFIG)
    directory = tmp_path / "cache" / cache_key(item, settings, CONFIG)
    record = engine.synthesize_item(item, settings, directory)
    before = {name: ((directory / name).read_bytes(), (directory / name).stat().st_mtime_ns)
              for name in ("track.wav", "record.json")}
    return item, settings, directory, record, before, spoken


def assert_source_unchanged(directory, before):
    for name, (content, timestamp) in before.items():
        assert (directory / name).read_bytes() == content
        assert (directory / name).stat().st_mtime_ns == timestamp


@pytest.mark.parametrize("old_pause,new_pause", [(1, 3), (3, 1), (5, 3), (5, 1), (1, 5)])
def test_recompose_keeps_both_speech_waveforms_bit_identical_and_moves_answer_subtitles(tmp_path, old_pause, new_pause):
    item, original, source, previous, before, _ = prepare(tmp_path, old_pause)
    settings = original.model_copy(update={"pause_seconds": new_pause})
    target = source.parent / cache_key(item, settings, CONFIG)
    cached = read_speech_cache(target, item, settings, model_signature(CONFIG), config=CONFIG)
    assert cached["_qa_source_pause_seconds"] == old_pause
    assert not target.exists(), "Preflight is read-only"
    base = recompose_qa_pause(cached, item, settings, target)
    final = compose_response_wait(base, item, settings, target)
    old_audio, new_audio = read_wav(source / "track.wav"), read_wav(target / "track.wav")
    q, a = previous["question_frames"], previous["answer_frames"]
    assert np.array_equal(new_audio[:q], old_audio[:q])
    assert np.array_equal(new_audio[-a:], old_audio[-a:])
    assert not np.count_nonzero(new_audio[q:q + new_pause * RATE])
    assert final["duration_frames"] == q + a + new_pause * RATE
    assert final["qa_pause_frames"] == new_pause * RATE
    assert final["model_signature"] == previous["model_signature"]
    assert final["execution_profile"] == previous["execution_profile"]
    for old, new in zip(previous["segments"], final["segments"]):
        delta = (new_pause - old_pause) * RATE if old["kind"] == "answer" else 0
        assert new["text"] == old["text"]
        assert new["start_frame"] == old["start_frame"] + delta
        assert new["end_frame"] == old["end_frame"] + delta
    assert record_matches(previous, item, original, model_signature(CONFIG))
    assert record_matches(final, item, settings, model_signature(CONFIG))
    assert not record_matches(final, item, original, model_signature(CONFIG))
    assert_source_unchanged(source, before)
    direct = read_speech_cache(target, item, settings, model_signature(CONFIG), config=CONFIG)
    assert "_qa_source_pause_seconds" not in direct


def test_old_cache_without_render_fields_still_reads_and_plays(tmp_path):
    item, settings, source, _, _, _ = prepare(tmp_path)
    base = read_json(source / "record.json")
    assert "render_signature" not in base
    assert "qa_pause_frames" not in base
    assert record_matches(base, item, settings, model_signature(CONFIG))
    assert read_speech_cache(source, item, settings, model_signature(CONFIG), config=CONFIG)


@pytest.mark.parametrize("change", ["question", "answer", "cues", "question_voice", "answer_voice",
                                   "speed", "pronunciation", "model", "voices"])
def test_other_audio_inputs_cannot_reuse_a_different_pause_cache(tmp_path, change):
    item, original, source, _, before, _ = prepare(tmp_path)
    settings = original.model_copy(update={"pause_seconds": 3})
    config = CONFIG.copy()
    if change in {"question", "answer"}:
        item = item.model_copy(update={change: getattr(item, change) + " Different words."})
    elif change == "cues":
        item = item.model_copy(update={"cues": [*item.cues, "Why you went"]})
    elif change == "question_voice":
        settings = settings.model_copy(update={"question_voice": "am_michael"})
    elif change == "answer_voice":
        settings = settings.model_copy(update={"answer_voice": "af_heart"})
    elif change == "speed":
        settings = settings.model_copy(update={"speed": 1.1})
    elif change == "pronunciation":
        item = item.model_copy(update={"pronunciations": {"Qingpu": "Ching poo"}})
    elif change == "model":
        config["sha256"] = "old-int8-must-not-match-fp32"
    else:
        config["voices_sha256"] = "different-voice-arrays"
    target = source.parent / cache_key(item, settings, config)
    assert read_speech_cache(target, item, settings, model_signature(config), config=config) is None
    assert not target.exists()
    assert_source_unchanged(source, before)


@pytest.mark.parametrize("tamper", ["hash", "frames", "signature"])
def test_damaged_alternate_cache_is_not_selected(tmp_path, tamper):
    item, original, source, _, _, _ = prepare(tmp_path)
    old = read_json(source / "record.json")
    if tamper == "hash":
        old["audio_sha256"] = "wrong"
    elif tamper == "frames":
        old["duration_frames"] += 1
    else:
        old["model_signature"] = "other-model"
    atomic_json(source / "record.json", old)
    settings = original.model_copy(update={"pause_seconds": 3})
    target = source.parent / cache_key(item, settings, CONFIG)
    assert read_speech_cache(target, item, settings, model_signature(CONFIG), config=CONFIG) is None


@pytest.mark.parametrize("during_write", [False, True])
def test_cancelled_recomposition_does_not_publish_partial_cache(tmp_path, during_write):
    item, original, source, _, before, _ = prepare(tmp_path)
    settings = original.model_copy(update={"pause_seconds": 5})
    target = source.parent / cache_key(item, settings, CONFIG)
    cached = read_speech_cache(target, item, settings, model_signature(CONFIG), config=CONFIG)
    class CancelFlag:
        checks = 0
        def is_set(self):
            self.checks += 1
            return self.checks >= (4 if during_write else 1)
    with pytest.raises(Cancelled):
        recompose_qa_pause(cached, item, settings, target, CancelFlag())
    assert not (target / "record.json").exists()
    assert not (target / "track.wav").exists()
    assert not list(target.glob("*.tmp"))
    assert_source_unchanged(source, before)


def test_failed_record_publication_cleans_new_destination_and_keeps_source(tmp_path, monkeypatch):
    item, original, source, _, before, _ = prepare(tmp_path)
    settings = original.model_copy(update={"pause_seconds": 3})
    target = source.parent / cache_key(item, settings, CONFIG)
    cached = read_speech_cache(target, item, settings, model_signature(CONFIG), config=CONFIG)
    def full_disk(*args, **kwargs):
        raise OSError("No space left")
    monkeypatch.setattr("app.paths.atomic_json", full_disk)
    with pytest.raises(OSError):
        recompose_qa_pause(cached, item, settings, target)
    assert not (target / "record.json").exists()
    assert not (target / "track.wav").exists()
    assert not list(target.glob("*.tmp"))
    assert_source_unchanged(source, before)


def test_worker_gap_change_never_loads_model_and_export_subtitles_use_new_timeline(tmp_path, monkeypatch):
    item, original, source, _, before, _ = prepare(tmp_path)
    settings = original.model_copy(update={"pause_seconds": 5})
    target = source.parent / cache_key(item, settings, CONFIG)
    def forbidden(*args, **kwargs):
        pytest.fail("Changing only QA pause must not run TTS")
    monkeypatch.setattr("app.engine.SpeechEngine", forbidden)
    incoming, outgoing = queue.Queue(), queue.Queue()
    incoming.put({"job_id": "pause-only", "attempt_id": 4, "items": [item.model_dump()],
                  "settings": settings.model_dump(), "edition": "trial", "work_dirs": {item.id: str(target)},
                  "execution_profile": {"provider": "DmlExecutionProvider", "threads": 1, "device_id": 2}})
    incoming.put(None)
    worker_main(incoming, outgoing, threading.Event(), CONFIG)
    events = [event for event in outgoing.queue if event["event"] != "stage"]
    assert [event["event"] for event in events] == ["record", "done"]
    assert events[0]["cached"] is True and events[1]["generated_count"] == 0
    assert all(event["attempt_id"] == 4 for event in events)
    record = events[0]["record"]
    exported = export_project(tmp_path / "exports", "Pause regression", [record])
    assert exported["embedded_subtitles"]["verified"]
    assert exported["total_frames"] == record["question_frames"] + record["answer_frames"] + 5 * RATE
    lrc = (tmp_path / "exports" / exported["lrc"]).read_text("utf-8")
    assert "Qingpu" in lrc and all(cue in lrc for cue in item.cues)
    assert_source_unchanged(source, before)

