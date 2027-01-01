"""Signal, timeline, portability and untrusted-text export regression tests."""
from copy import deepcopy
import json
import re

import numpy as np
import pytest

from app.audio import (RATE, decode_audio, process_audio, read_wav, signal_stats,
                       write_mp3, write_wav)
from app.exporter import _player, export_project


def tone(frames, amplitude=.1):
    t = np.arange(frames) / RATE
    return (amplitude * np.sin(2 * np.pi * 223 * t)).astype(np.float32)


@pytest.mark.parametrize("frames", [24_000, 24_001, 28_536, 50_321])
def test_enhanced_processing_keeps_frames_and_encodes_gaplessly(tmp_path, frames):
    x = tone(frames)
    # One large transient exercises limiter attack and latency compensation.
    x[frames // 2] = 2.0
    processed, stats = process_audio(x)
    assert processed.dtype == np.float32
    assert len(processed) == frames
    assert stats["frames_preserved"]
    assert stats["after"]["peak"] <= .89001
    assert stats["after"]["clipping_frames"] == 0
    target = tmp_path / "中文 空格" / "学习音频.mp3"
    encoded = write_mp3(target, processed, title="中文标题")
    assert encoded["frames"] == frames
    assert len(decode_audio(target)) == frames
    assert encoded["bytes"] == target.stat().st_size
    assert re.fullmatch("[a-f0-9]{64}", encoded["sha256"])


def test_normalization_then_enhancement_uses_expected_level():
    processed, stats = process_audio(tone(RATE * 2))
    assert -16.1 < signal_stats(processed)["rms_dbfs"] < -15.9
    assert stats["enhancement_gain_db"] == 6


@pytest.mark.parametrize("audio", [np.zeros(1000), np.array([]), np.array([0., np.nan])])
def test_invalid_signals_are_rejected(audio):
    with pytest.raises(ValueError):
        process_audio(audio)


def test_wav_round_trip_is_float_exact(tmp_path):
    x = tone(24013)
    target = tmp_path / "wav 空格" / "录音.wav"
    write_wav(target, x)
    assert np.array_equal(read_wav(target), x)


def record(tmp_path, key="item", question="Where is your hometown?", cues=None):
    cues = cues or []
    qframes, aframes, pause = 24_000, 31_321, RATE
    qtexts = [question] + (["You should say:", *cues] if cues else [])
    segments = []
    step = qframes // len(qtexts)
    for n, text in enumerate(qtexts):
        segments.append({"kind": "question", "text": text, "start_frame": n * step,
                         "end_frame": qframes if n == len(qtexts) - 1 else (n + 1) * step})
    segments.append({"kind": "answer", "text": "My hometown is a peaceful place.",
                     "start_frame": qframes + pause, "end_frame": qframes + pause + aframes})
    source = tmp_path / (key + ".wav")
    write_wav(source, np.concatenate([tone(qframes), np.zeros(pause, np.float32), tone(aframes)]))
    return {"id": key, "topic": "家乡", "part": 1, "question": question,
            "answer": "My hometown is a peaceful place.", "cues": cues,
            "track_path": str(source), "question_frames": qframes, "answer_frames": aframes,
            "segments": segments, "duration_frames": qframes + pause + aframes,
            "voice_question": "af_heart", "voice_answer": "am_michael"}


def test_export_full_timeline_preserves_text_frames_and_local_links(tmp_path):
    records = [record(tmp_path, "one"), record(tmp_path, "two", "Describe a trip.",
                                               ["Where you went", "Who you travelled with"])]
    output = tmp_path / "可移动 导出"
    result = export_project(output, "我的学习录音", records)
    assert result["total_frames"] == sum(r["duration_frames"] for r in records) + RATE
    assert len(decode_audio(output / result["full_mp3"])) == result["total_frames"]
    assert result["tracks"][1]["start_frame"] == records[0]["duration_frames"] + RATE
    assert result["tracks"][1]["cues"] == records[1]["cues"]
    assert result["tracks"][1]["answer"] == records[1]["answer"]
    assert all((output / name).is_file() for name in result["files"])
    serialized = (output / "export.json").read_text(encoding="utf-8")
    assert "track_path" not in serialized
    assert str(tmp_path) not in serialized
    assert json.loads(serialized)["validation"]["exact_decoded_frames"]
    lrc = (output / result["lrc"]).read_text(encoding="utf-8")
    assert "You should say:" in lrc
    assert "Who you travelled with" in lrc
    stamps = [int(m) * 6000 + int(s) * 100 + int(c)
              for m, s, c in re.findall(r"\[(\d+):(\d+)\.(\d+)\]", lrc)]
    assert stamps == sorted(stamps)
    player = (output / result["index"]).read_text(encoding="utf-8")
    assert "data-seek" in player and "timeupdate" in player and "textContent" in player
    assert "https://" not in player and "fetch(" not in player
    assert 'id="track-search"' in player and 'id="search-count"' in player
    assert "QuestionSearch" in player and "QuestionPlayer" in player
    assert 'src="/static/' not in player and '<script src=' not in player


def test_export_html_injection_is_data_not_executable_markup(tmp_path):
    evil = "</script><img src=x onerror=alert(1)>"
    item = record(tmp_path, question=evil)
    item["topic"] = evil
    output = tmp_path / "safe"
    result = export_project(output, evil, [item])
    player = (output / "index.html").read_text(encoding="utf-8")
    assert "</script><img" not in player
    assert "&lt;/script&gt;&lt;img" in player
    assert "\\u003c/script\\u003e" in player
    assert "onerror=alert(1)>" not in player.replace("&gt;", "")
    assert all("/../" not in "/" + path for path in result["files"])


def test_export_player_encodes_filename_fragment_and_percent_characters(tmp_path):
    item = record(tmp_path, "item#100%")
    output = tmp_path / "special"
    export_project(output, "学习#100%", [item])
    player = (output / "index.html").read_text(encoding="utf-8")
    assert 'href="tracks/0001_item%23100%25.mp3"' in player
    assert "map(encodeURIComponent)" in player


@pytest.mark.parametrize("change", ["overlap", "out_of_bounds", "missing_answer", "missing_cue", "duration"])
def test_invalid_timeline_or_text_cannot_be_exported(tmp_path, change):
    item = deepcopy(record(tmp_path, cues=["Where you went"]))
    if change == "overlap":
        item["segments"][1]["start_frame"] = 0
    elif change == "out_of_bounds":
        item["segments"][-1]["end_frame"] += 1
    elif change == "missing_answer":
        item["segments"][-1]["text"] = "Something different."
    elif change == "missing_cue":
        item["cues"].append("What you did")
    else:
        item["duration_frames"] += 1
    output = tmp_path / "invalid"
    with pytest.raises(ValueError):
        export_project(output, "Test", [item])
    assert not output.exists()


def question_record(tmp_path, key="question"):
    item = record(tmp_path, key, "Describe a trip.", ["Where you went", "What you did"])
    write_wav(tmp_path / (key + ".wav"), tone(item["question_frames"]))
    item.update(mode="questions", answer="", answer_frames=0, voice_answer=None,
                duration_frames=item["question_frames"],
                segments=[segment for segment in item["segments"] if segment["kind"] == "question"])
    return item


def test_question_exports_include_cues_and_omit_answer_labels(tmp_path):
    item = question_record(tmp_path)
    output = tmp_path / "questions"
    result = export_project(output, "Questions", [item])
    assert result["mode"] == "auto" and result["tracks"][0]["mode"] == "questions"
    assert result["tracks"][0]["voice_answer"] is None
    assert result["tracks"][0]["cues"] == item["cues"]
    assert result["tracks"][0]["answer"] == ""
    for text_file in [result["txt"], result["tracks"][0]["txt"]]:
        text = (output / text_file).read_text("utf-8")
        assert "A:" not in text
        assert "Where you went" in text and "What you did" in text
    assert "My hometown" not in (output / result["lrc"]).read_text("utf-8")


@pytest.mark.parametrize("change", ["answer", "answer_frames", "answer_segment", "extra_pause"])
def test_question_exports_reject_answer_content_or_extra_pause(tmp_path, change):
    item = question_record(tmp_path)
    if change == "answer":
        item["answer"] = "Unexpected answer."
    elif change == "answer_frames":
        item["answer_frames"] = 1
    elif change == "answer_segment":
        item["segments"][-1]["kind"] = "answer"
    else:
        item["duration_frames"] += RATE
    output = tmp_path / "invalid"
    with pytest.raises(ValueError):
        export_project(output, "Questions", [item])
    assert not output.exists()


def test_export_mixes_question_and_legacy_qa_recordings_with_correct_subtitles(tmp_path):
    items = [question_record(tmp_path), record(tmp_path, "legacy")]
    result = export_project(tmp_path / "mixed", "Mixed", items)
    assert result["mode"] == "auto"
    assert [track["mode"] for track in result["tracks"]] == ["questions", "qa"]
    assert result["tracks"][1]["start_frame"] == items[0]["duration_frames"] + RATE
    txt = (tmp_path / "mixed" / result["txt"]).read_text("utf-8")
    assert txt.count("A:") == 1
    assert items[1]["answer"] in txt


def test_player_search_embeds_only_exported_records_and_supports_old_track_metadata():
    # A legacy track need not contain the new optional answer/cues fields.
    track = {"topic": "旅行", "part": 2, "question": "Describe a journey.",
             "start_frame": 24000, "mp3": "tracks/one.mp3", "lrc": "tracks/one.lrc",
             "txt": "tracks/one.txt"}
    player = _player("Offline", [track], [], "full.mp3")
    data = re.search(r'<script id="catalogue" type="application/json">(.*?)</script>', player, re.S)
    assert json.loads(data[1])["tracks"] == [track]
    assert 'data-track-index="0"' in player
    assert 'data-item="0"' in player and 'data-seek="0"' in player
    assert "搜索不会中断播放" in player
    assert player.count("<script") == 3
    assert player.count("</script>") == 3


def test_player_optional_search_text_cannot_end_json_script_or_inject_markup():
    evil = "</ScRiPt><img src=x onerror=alert(1)>\u2028\u2029"
    track = {"topic": "Safe", "part": 1, "question": "A question?", "cues": [evil],
             "answer": evil, "start_frame": 0, "mp3": "one.mp3", "lrc": "one.lrc", "txt": "one.txt"}
    player = _player("Safe", [track], [], "full.mp3")
    data = re.search(r'<script id="catalogue" type="application/json">(.*?)</script>', player, re.S)
    assert json.loads(data[1])["tracks"][0]["answer"] == evil
    assert json.loads(data[1])["tracks"][0]["cues"] == [evil]
    assert "</ScRiPt>" not in player and '<img src=x' not in player
    assert player.count("</script>") == 3
