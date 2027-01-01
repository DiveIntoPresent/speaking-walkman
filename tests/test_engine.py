import threading
import queue

import numpy as np
import pytest

from app.domain import GenerationSettings, QuestionItem
from app.engine import (Cancelled, SpeechEngine, sentence_chunks, audio_settings,
                        synthesis_signature, cache_key, record_matches)
from app.paths import content_sha
from app.exporter import export_project


def test_sentence_chunking_preserves_abbreviations_and_long_content():
    text = "Dr. Smith works in the U.S. He spent 2.5 years studying AI.\n" + " ".join(["word"] * 100) + "."
    chunks = sentence_chunks(text)
    assert " ".join(chunks) == " ".join(text.split())
    assert all(len(x.split()) <= 45 for x in chunks)
    assert chunks[0].startswith("Dr. Smith")
    assert "2.5" in " ".join(chunks)


def mock_engine():
    engine = SpeechEngine.__new__(SpeechEngine)
    engine.signature = "mock-model-signature"
    spoken = []
    def create(text, voice, speed):
        spoken.append((text, voice, speed))
        t = np.arange(7200, dtype=np.float32) / 24000
        return (.12 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    engine.create = create
    return engine, spoken


def test_cues_pronunciation_subtitles_and_export_roundtrip(tmp_path):
    engine, spoken = mock_engine()
    item = QuestionItem(id="q0001", topic="旅行", part=2,
        question="Describe a trip to Qingpu.", cues=["Who you went with", "What you did"],
        answer="I visited Qingpu. It was beautiful.", pronunciations={"Qingpu": "Ching poo"})
    record = engine.synthesize_item(item, GenerationSettings(), tmp_path / "cache")
    assert any("Ching poo" in x[0] for x in spoken)
    assert not any("Qingpu" in x[0] for x in spoken)
    assert "Qingpu" in " ".join(x["text"] for x in record["segments"])
    assert sum(x[0].count("You should say:") for x in spoken) == 1
    assert record["duration_frames"] == record["question_frames"] + record["answer_frames"] + 24000
    assert record["signal"]["clipping_frames"] == 0
    result = export_project(tmp_path / "exports", "测试项目", [record])
    assert result["validation"]["text_coverage"]
    assert result["total_frames"] == record["duration_frames"]
    txt = (tmp_path / "exports" / result["txt"]).read_text("utf-8")
    assert "Qingpu" in txt and "Ching poo" not in txt
    assert "You should say:" in txt


def test_cancel_stops_before_creating_any_audio(tmp_path):
    engine, spoken = mock_engine()
    flag = threading.Event()
    flag.set()
    item = QuestionItem(id="q1", question="Are you ready?", answer="Yes, I am.")
    with pytest.raises(Cancelled):
        engine.synthesize_item(item, GenerationSettings(), tmp_path, cancel=flag)
    assert spoken == []
    assert not (tmp_path / "track.wav").exists()


def test_questions_mode_ignores_answer_voice_and_pause_and_exports_only_question(tmp_path):
    engine, spoken = mock_engine()
    item = QuestionItem(id="q1", topic="Travel", part=2,
                        question="Describe a trip to Qingpu.",
                        cues=["Who you went with", "What you did"],
                        answer="This answer must never be spoken.",
                        pronunciations={"Qingpu": "Ching poo"})
    settings = GenerationSettings(mode="questions", pause_seconds=5,
                                  question_voice="af_heart", answer_voice="am_michael")
    record = engine.synthesize_item(item, settings, tmp_path / "cache")
    assert record["mode"] == "questions"
    assert record["answer"] == "" and record["answer_frames"] == 0
    assert record["voice_answer"] is None
    assert record["duration_frames"] == record["question_frames"]
    assert all(kind == "question" for kind in [segment["kind"] for segment in record["segments"]])
    assert all(voice == "af_heart" for _, voice, _ in spoken)
    assert sum(text.count("You should say:") for text, _, _ in spoken) == 1
    assert "must never" not in " ".join(text for text, _, _ in spoken)
    result = export_project(tmp_path / "exports", "Questions", [record])
    assert result["mode"] == "auto"
    txt = (tmp_path / "exports" / result["txt"]).read_text("utf-8")
    lrc = (tmp_path / "exports" / result["lrc"]).read_text("utf-8")
    assert "A:" not in txt and "must never" not in txt + lrc
    assert "Qingpu" in txt + lrc and "Ching poo" not in txt + lrc
    assert all(cue in txt + lrc for cue in item.cues)


def test_questions_mode_accepts_blank_answer_and_keeps_intertrack_one_second(tmp_path):
    engine, _ = mock_engine()
    settings = GenerationSettings(mode="questions")
    records = [engine.synthesize_item(QuestionItem(id=f"q{index}", question="Are you ready?", answer=""),
                                     settings, tmp_path / str(index)) for index in range(2)]
    result = export_project(tmp_path / "exports", "Questions", records)
    assert result["total_frames"] == sum(record["duration_frames"] for record in records) + 24000
    assert result["tracks"][1]["start_frame"] == records[0]["duration_frames"] + 24000


def test_cache_keys_preserve_legacy_qa_and_isolate_question_mode():
    item = QuestionItem(id="q1", question="Why?", answer="Because.")
    qa, questions = GenerationSettings(mode="qa"), GenerationSettings(mode="questions")
    legacy = qa.model_dump(exclude={"mode", "unanswered_pause_seconds"})
    assert audio_settings(qa) == legacy
    assert synthesis_signature(item, qa) == content_sha({"question": item.question, "cues": item.cues,
        "answer": item.answer, "pronunciations": item.pronunciations, "settings": legacy})
    config = {"sha256": "model", "voices_sha256": "voices"}
    assert cache_key(item, qa, config) != cache_key(item, questions, config)
    changed = item.model_copy(update={"answer": "A completely different answer."})
    changed_settings = questions.model_copy(update={"answer_voice": "af_heart", "pause_seconds": 5})
    assert cache_key(item, questions, config) == cache_key(changed, changed_settings, config)
    assert synthesis_signature(item, questions) == synthesis_signature(changed, changed_settings)
    legacy_record = {"id": item.id, "question": item.question, "cues": [], "answer": item.answer,
                     "input_signature": synthesis_signature(item, qa)}
    assert record_matches(legacy_record, item, qa)
    assert not record_matches(legacy_record, item, questions)


def test_worker_automatically_selects_parts_and_cannot_hide_answer_with_legacy_mode(tmp_path, monkeypatch):
    from app.engine import worker_main
    engine, spoken = mock_engine()
    monkeypatch.setattr("app.engine.SpeechEngine", lambda config: engine)
    item = QuestionItem(id="q1", question="Where is Qingpu?", answer="It is in Shanghai.")
    requests, responses = queue.Queue(), queue.Queue()
    work_dirs = {item.id: str(tmp_path / "same-cache")}
    for job_id, settings, current in [
            ("qa", GenerationSettings(), item),
            ("questions", GenerationSettings(mode="qa"), item.model_copy(update={"answer": ""})),
            ("reused", GenerationSettings(mode="questions", pause_seconds=5, answer_voice="af_heart"),
             item.model_copy(update={"answer": ""})),
            ("forged", GenerationSettings(mode="questions"), item.model_copy(update={"answer": "word " * 301}))]:
        requests.put({"job_id": job_id, "settings": settings.model_dump(), "edition": "trial",
                      "items": [current.model_dump()], "work_dirs": work_dirs})
    requests.put(None)
    worker_main(requests, responses, threading.Event(), {})
    events = []
    while not responses.empty():
        events.append(responses.get())
    failed = [event for event in events if event["event"] == "failed"]
    assert len(failed) == 1 and failed[0]["job_id"] == "forged"
    results = {event["job_id"]: event for event in events if event["event"] == "record"}
    assert results["qa"]["cached"] is False
    assert results["qa"]["record"]["mode"] == "qa"
    assert results["questions"]["cached"] is False
    assert results["reused"]["cached"] is True
    assert results["reused"]["record"]["mode"] == "questions"
    assert results["reused"]["record"]["answer"] == ""
    assert len(spoken) == 3


def test_automatic_signatures_reuse_legacy_cache_only_when_actual_spoken_text_matches():
    item = QuestionItem(id="q1", question="Why?", answer="Because.")
    config = {"sha256": "model", "voices_sha256": "voices"}
    auto = GenerationSettings()
    qa = auto.model_copy(update={"mode": "qa"})
    questions = auto.model_copy(update={"mode": "questions"})
    assert cache_key(item, auto, config) == cache_key(item, qa, config)
    assert synthesis_signature(item, auto) == synthesis_signature(item, qa)
    assert cache_key(item, auto, config) != cache_key(item, questions, config)
    blank = item.model_copy(update={"answer": ""})
    assert cache_key(blank, auto, config) == cache_key(blank, questions, config)
    assert synthesis_signature(blank, auto) == synthesis_signature(blank, questions)
    assert cache_key(blank, auto, config) != cache_key(item, auto, config)


def test_automatic_mixed_audio_has_answer_pause_only_for_answered_item(tmp_path):
    engine, spoken = mock_engine()
    settings = GenerationSettings(pause_seconds=5)
    items = [QuestionItem(id="q1", question="Why?", answer="Because it helps."),
             QuestionItem(id="q2", question="Describe a journey.", cues=["Where you went", "What you did"], answer="")]
    records = [engine.synthesize_item(item, settings, tmp_path / item.id) for item in items]
    assert [record["mode"] for record in records] == ["qa", "questions"]
    assert records[0]["duration_frames"] == records[0]["question_frames"] + 5 * 24000 + records[0]["answer_frames"]
    assert records[1]["duration_frames"] == records[1]["question_frames"]
    result = export_project(tmp_path / "export", "Mixed", records)
    assert result["mode"] == "auto"
    assert result["total_frames"] == sum(record["duration_frames"] for record in records) + 24000
    text = (tmp_path / "export" / result["txt"]).read_text("utf-8")
    assert text.count("A:") == 1 and "Because it helps." in text
    assert all(cue in text for cue in items[1].cues)
