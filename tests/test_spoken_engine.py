"""Speech preparation changes only affected inputs, never captions or the model."""
from copy import deepcopy
from pathlib import Path
import queue
import threading

import numpy as np
import pytest

from app.domain import GenerationSettings, QuestionItem
from app.engine import (PIPELINE_VERSION, SpeechEngine, audio_settings, cache_key,
                        model_signature, read_speech_cache, record_matches,
                        inference_chunks, sentence_chunks, speech_work,
                        synthesis_signature, worker_main)
from app.limits import count_words
from app.paths import atomic_json, content_sha
from app.spoken_text import LEGACY_SPOKEN_TEXT_VERSION, SPOKEN_TEXT_VERSION


CONFIG = {"sha256": "same-fp32-model", "voices_sha256": "same-voices"}


def legacy_signature(item, settings):
    from app.domain import effective_settings
    actual = effective_settings(item, settings)
    return content_sha({"question": item.question, "cues": item.cues,
                        "answer": item.answer if actual.mode == "qa" else "",
                        "pronunciations": item.pronunciations,
                        "settings": audio_settings(actual)})


def legacy_key(item, settings):
    from app.domain import effective_settings
    actual = effective_settings(item, settings)
    content = {key: value for key, value in item.model_dump().items()
               if key not in {"source_lines", "topic", "part"}}
    if actual.mode == "questions":
        content["answer"] = ""
    return content_sha({"item": content, "settings": audio_settings(actual),
                        "model": CONFIG["sha256"], "voices": CONFIG["voices_sha256"],
                        "pipeline": "onnx-sentence-v1"})


def engine_fixture():
    engine = SpeechEngine.__new__(SpeechEngine)
    engine.signature = model_signature(CONFIG)
    spoken = []
    def create(text, voice, speed):
        spoken.append((text, voice, speed))
        t = np.arange(7200, dtype=np.float32) / 24000
        return (.12 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    engine.create = create
    return engine, spoken


@pytest.mark.parametrize("mode", ["auto", "qa", "questions"])
def test_unaffected_keys_are_byte_identical_to_rc6(mode):
    item = QuestionItem(id="q1", question="What did you do?", answer="I walked home.")
    settings = GenerationSettings(mode=mode)
    assert synthesis_signature(item, settings) == legacy_signature(item, settings)
    assert cache_key(item, settings, CONFIG) == legacy_key(item, settings)
    assert synthesis_signature(item, settings, spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION) == legacy_signature(item, settings)
    assert PIPELINE_VERSION == "onnx-sentence-v1"
    assert model_signature(CONFIG) == content_sha({"model": CONFIG["sha256"], "voices": CONFIG["voices_sha256"],
                                                  "pipeline": "onnx-sentence-v1"})


@pytest.mark.parametrize("field", ["question", "cues", "answer"])
def test_only_changed_spoken_inputs_gain_conditional_cache_marker(field):
    values = {"id": "q1", "question": "What happened?", "answer": "We talked."}
    values[field] = ["What he/she did"] if field == "cues" else "Tell him/her about it."
    item = QuestionItem(**values)
    settings = GenerationSettings()
    assert synthesis_signature(item, settings) != legacy_signature(item, settings)
    assert cache_key(item, settings, CONFIG) != legacy_key(item, settings)
    assert synthesis_signature(item, settings, spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION) == legacy_signature(item, settings)
    assert cache_key(item, settings, CONFIG, spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION) == legacy_key(item, settings)


def test_ignored_answer_does_not_invalidate_question_only_cache():
    item = QuestionItem(id="q1", question="Describe a visit.", answer="Tell him/her.")
    settings = GenerationSettings(mode="questions")
    assert cache_key(item, settings, CONFIG) == legacy_key(item, settings)
    assert synthesis_signature(item, settings) == legacy_signature(item, settings)


def test_existing_manual_full_phrase_keeps_its_old_cache():
    item = QuestionItem(id="q1", question="Tell him/her.", answer="Yes.",
                        pronunciations={"him/her": "him or her"})
    settings = GenerationSettings()
    assert cache_key(item, settings, CONFIG) == legacy_key(item, settings)
    assert synthesis_signature(item, settings) == legacy_signature(item, settings)
    changed = item.model_copy(update={"pronunciations": {"her": "hur"}})
    assert synthesis_signature(changed, settings) != legacy_signature(changed, settings)


def test_model_receives_separate_words_while_captions_keep_original(tmp_path):
    engine, spoken = engine_fixture()
    item = QuestionItem(id="q1", part=2, question="Describe him/her.",
                        cues=["What he / she did", "A shop/store/company"],
                        answer="I saw her/him yesterday.")
    settings = GenerationSettings()
    record = engine.synthesize_item(item, settings, tmp_path / "cache")
    inputs = [row[0] for row in spoken]
    assert inputs[0] == "Describe him or her."
    assert "What he or she did" in inputs
    assert "A shop or store or company" in inputs
    assert inputs[-1] == "I saw her or him yesterday."
    assert all("/" not in text and "slash" not in text and "himorher" not in text for text in inputs)
    assert record["question"] == item.question and record["cues"] == item.cues and record["answer"] == item.answer
    assert record["spoken_text_version"] == SPOKEN_TEXT_VERSION
    captions = " ".join(row["text"] for row in record["segments"])
    assert "him/her" in captions and "he / she" in captions and "shop/store/company" in captions
    assert "him or her" not in captions
    work = speech_work(item, settings)
    assert work == {"characters": sum(map(len, inputs)), "words": sum(map(count_words, inputs)), "segments": len(inputs)}
    assert speech_work(item, settings, spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION)["words"] < work["words"]


def test_affected_legacy_record_is_playable_only_under_historical_rule(tmp_path):
    engine, _ = engine_fixture()
    item = QuestionItem(id="q1", question="Tell him/her.", answer="Yes.")
    settings = GenerationSettings()
    directory = tmp_path / "old"
    record = engine.synthesize_item(item, settings, directory)
    old = deepcopy(record)
    old.pop("spoken_text_version")
    old["input_signature"] = legacy_signature(item, settings)
    # Render metadata is optional on original rc5/rc6 QA speech records.
    old.pop("render_signature", None)
    old.pop("response_wait_frames", None)
    atomic_json(directory / "record.json", old)
    assert not record_matches(old, item, settings)
    assert record_matches(old, item, settings, spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION)
    assert read_speech_cache(directory, item, settings, config=CONFIG) is None


def test_unaffected_legacy_record_is_reused_without_rewriting(tmp_path):
    engine, _ = engine_fixture()
    item = QuestionItem(id="q1", question="What happened?", answer="We talked.")
    settings = GenerationSettings()
    directory = tmp_path / "old"
    record = engine.synthesize_item(item, settings, directory)
    record.pop("spoken_text_version")
    atomic_json(directory / "record.json", record)
    before = {name: (directory / name).stat().st_mtime_ns for name in ("track.wav", "record.json")}
    assert read_speech_cache(directory, item, settings, config=CONFIG)
    assert {name: (directory / name).stat().st_mtime_ns for name in before} == before


def test_worker_preview_uses_shared_rules_once_and_rechecks_expansion(tmp_path, monkeypatch):
    engine, spoken = engine_fixture()
    monkeypatch.setattr("app.engine.SpeechEngine", lambda config: engine)
    requests, responses = queue.Queue(), queue.Queue()
    for index, (text, prepared) in enumerate([("him/her", False), ("him/her", True), ("him/her " * 7, False)]):
        requests.put({"kind": "pronunciation_preview", "job_id": str(index), "text": text,
                      "text_preprocessed": prepared, "path": str(tmp_path / f"preview{index}.wav"),
                      "voice": "am_michael", "speed": 1.0})
    requests.put(None)
    worker_main(requests, responses, threading.Event(), {})
    assert [row[0] for row in spoken] == ["him or her", "him/her"]
    events = []
    while not responses.empty():
        events.append(responses.get())
    assert [event["job_id"] for event in events if event["event"] == "preview_done"] == ["0", "1"]
    assert [event["job_id"] for event in events if event["event"] == "failed"] == ["2"]


def test_reference_bank_reuses_564_items_and_invalidates_24_without_model_load():
    from app.parser import parse_text
    bank = next(path for path in (Path(__file__).resolve().parents[1] / "assets/banks").glob("*.txt")
                if path.stat().st_size > 200000)
    items = parse_text(bank.read_text(encoding="utf-8-sig")).items
    settings = GenerationSettings()
    changed = [item for item in items if cache_key(item, settings, CONFIG) != legacy_key(item, settings)]
    assert len(items) == 588 and len(changed) == 24
    assert sum(synthesis_signature(item, settings) == legacy_signature(item, settings) for item in items) == 564


@pytest.mark.parametrize("group, expected", [
    ("him / her", "him or her"),
    ("her / him", "her or him"),
    ("shop / store / company", "shop or store or company"),
    ("company / shop / store", "company or shop or store"),
])
def test_spaced_options_are_atomic_at_original_45_word_cut(tmp_path, group, expected):
    text = " ".join(["word"] * 44) + " " + group + "."
    legacy = sentence_chunks(text)
    current = inference_chunks(text)
    assert " ".join(current) == " ".join(legacy) == text
    assert current[0] == " ".join(["word"] * 44)
    assert current[1] == group + "."
    assert inference_chunks(text, spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION) == legacy
    engine, model_inputs = engine_fixture()
    item = QuestionItem(id="q1", question=text, answer="")
    settings = GenerationSettings()
    record = engine.synthesize_item(item, settings, tmp_path / "cache")
    assert model_inputs[1][0] == expected + "."
    assert all("/" not in spoken for spoken, _, _ in model_inputs)
    assert " ".join(segment["text"] for segment in record["segments"]) == text
    assert synthesis_signature(item, settings) != legacy_signature(item, settings)
    assert synthesis_signature(item, settings, spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION) == legacy_signature(item, settings)
    assert speech_work(item, settings)["words"] == sum(count_words(row[0]) for row in model_inputs)


def test_manual_entire_spaced_option_at_cut_gets_new_key_but_legacy_stays_reproducible(tmp_path):
    text = " ".join(["word"] * 44) + " him / her."
    item = QuestionItem(id="q1", question=text, answer="", pronunciations={"him / her": "our guest"})
    settings = GenerationSettings()
    assert cache_key(item, settings, CONFIG) != legacy_key(item, settings)
    assert synthesis_signature(item, settings) != legacy_signature(item, settings)
    assert cache_key(item, settings, CONFIG, spoken_text_version=LEGACY_SPOKEN_TEXT_VERSION) == legacy_key(item, settings)
    engine, inputs = engine_fixture()
    engine.synthesize_item(item, settings, tmp_path / "cache")
    assert inputs[1][0] == "our guest."
    item = item.model_copy(update={"pronunciations": {"her": "hur"}})
    engine, inputs = engine_fixture()
    engine.synthesize_item(item, settings, tmp_path / "word-cache")
    assert inputs[1][0] == "him or hur."


def test_unknown_slashes_and_normal_text_retain_legacy_chunk_boundaries():
    for tail in ("ordinary words here.", "unknown / other.", "https://example.test/him/her"):
        text = " ".join(["word"] * 44) + " " + tail
        assert inference_chunks(text) == sentence_chunks(text)
        item = QuestionItem(id="q1", question=text, answer="")
        assert cache_key(item, GenerationSettings(), CONFIG) == legacy_key(item, GenerationSettings())


def test_atomic_options_make_progress_in_tiny_inference_windows():
    assert sentence_chunks("him / her", max_words=1, preserve_alternatives=True) == ["him / her"]
