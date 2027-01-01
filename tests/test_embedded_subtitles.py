"""Default B-profile text tags are verified before an MP3 is published."""
from copy import deepcopy
import hashlib
from pathlib import Path
import re

import numpy as np
import pytest
from mutagen.id3 import ID3

from app import audio
from app.audio import RATE, decode_audio, stream_mp3, write_mp3
from app.domain import GenerationSettings, QuestionItem
from app.engine import Cancelled
from app.exporter import export_project
from app.paths import file_sha
from app.subtitles import PROFILE, build_subtitles, mpeg_payload_sha256
from test_engine import mock_engine


def tone(frames=RATE * 2):
    return (.1 * np.sin(np.arange(frames) * (2 * np.pi * 220 / RATE))).astype(np.float32)


def example_subtitles():
    return build_subtitles("中文题库", [
        {"text": "Are you ready?", "start_frame": 0, "end_frame": RATE // 2},
        {"text": "Yes, I am.", "start_frame": RATE, "end_frame": RATE * 3 // 2}])


def lrc_events(text):
    result = []
    for line in text.splitlines():
        match = re.fullmatch(r"\[(\d+):(\d{2})\.(\d{2})\](.*)", line)
        if match:
            minutes, seconds, centiseconds, body = match.groups()
            result.append((body, int(minutes) * 60000 + int(seconds) * 1000 + int(centiseconds) * 10))
    return result


def assert_tags_match(path, lrc):
    tag = ID3(path)
    assert tag.version == (2, 3, 0)
    assert len(tag.getall("USLT")) == len(tag.getall("SYLT")) == 1
    uslt, sylt = tag.getall("USLT")[0], tag.getall("SYLT")[0]
    assert int(uslt.encoding) == int(sylt.encoding) == 1
    assert uslt.lang == sylt.lang == "eng" and uslt.desc == sylt.desc == ""
    assert uslt.text == lrc
    assert sylt.format == 2 and sylt.type == 1
    expected = lrc_events(lrc)
    assert sylt.text == [("\n" + text if index and text else text, ms)
                         for index, (text, ms) in enumerate(expected)]
    assert any(not text for text, milliseconds in expected)
    return tag


def test_event_source_resolves_collisions_consistently_and_supports_long_timestamps():
    bundle = build_subtitles("Long\nlesson]", [
        {"text": "First.", "start_frame": 1, "end_frame": 1000},
        {"text": "Second.", "start_frame": 1001, "end_frame": 2400},
        {"text": "Third.", "start_frame": 2400, "end_frame": 4800},
        {"text": "After one hundred minutes.", "start_frame": RATE * 6000 + 17,
         "end_frame": RATE * 6001 + 7}])
    assert bundle["events"] == [("First.", 0), ("Second.", 40), ("Third.", 100),
                                ("", 200), ("After one hundred minutes.", 6000000), ("", 6001000)]
    assert lrc_events(bundle["lrc"]) == bundle["events"]
    assert "[100:00.00]" in bundle["lrc"] and "[ti:Long lesson)]" in bundle["lrc"]
    times = [ms for text, ms in bundle["events"]]
    assert times == sorted(set(times))


@pytest.mark.parametrize("segments", [[], [{"text": "x", "start_frame": True, "end_frame": 10}],
    [{"text": "x", "start_frame": 2, "end_frame": 1}],
    [{"text": "Too short to display.", "start_frame": 0, "end_frame": 100}],
    [{"text": "x", "start_frame": 0, "end_frame": RATE * (0xFFFFFFFF // 1000 + 2)}]])
def test_invalid_or_unrepresentable_subtitles_are_rejected(segments):
    with pytest.raises(ValueError):
        build_subtitles("Invalid", segments)


def test_streamed_mp3_has_confirmed_b_tags_final_hash_and_unchanged_audio(tmp_path, monkeypatch):
    raw, embedded = tmp_path / "raw.mp3", tmp_path / "中文 MP3.mp3"
    samples = tone()
    write_mp3(raw, samples, title="中文标题")
    bundle = example_subtitles()
    # Whole-file reads would grow with the corpus. The tag path must not use one.
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(AssertionError("whole file read")))
    stats = stream_mp3(embedded, (samples[index:index + 1001] for index in range(0, len(samples), 1001)),
                       title="中文标题", subtitles=bundle)
    tag = assert_tags_match(embedded, bundle["lrc"])
    assert str(tag["TIT2"]) == "中文标题" and str(tag["TPE1"]) == "口语随身听制作器"
    assert mpeg_payload_sha256(raw) == mpeg_payload_sha256(embedded)
    assert np.array_equal(decode_audio(raw), decode_audio(embedded))
    assert stats["frames"] == len(samples)
    assert stats["bytes"] == embedded.stat().st_size and stats["sha256"] == file_sha(embedded)
    assert stats["embedded_subtitles"] == {
        "version": 1, "profile": PROFILE, "status": "verified", "verified": True,
        "event_count": 4, "nonempty_count": 2, "id3_version": "2.3.0", "uslt": "lrc",
        "sylt_format": 2, "sylt_type": 1, "audio_payload_unchanged": True}


def test_export_tags_all_tracks_and_full_collection_without_touching_speech_cache(tmp_path):
    engine, spoken = mock_engine()
    settings = GenerationSettings(unanswered_pause_seconds={"part2": 2})
    items = [QuestionItem(id="qa", part=1, topic="Daily life", question="Ready?", answer="Yes, I am."),
             QuestionItem(id="q", part=2, topic="A journey", question="Describe a journey.",
                          cues=["Where you went", "Why you enjoyed it"], answer="")]
    records = [engine.synthesize_item(item, settings, tmp_path / "cache" / item.id) for item in items]
    sources = {record["track_path"]: (file_sha(Path(record["track_path"])),
               Path(record["track_path"]).stat().st_mtime_ns) for record in records}
    count = len(spoken)
    for suffix in ("first", "repeat"):
        output = tmp_path / suffix
        result = export_project(output, "中文练习", records)
        assert result["embedded_subtitles"] == {"version": 1, "profile": PROFILE, "status": "verified",
                "verified": True, "track_count": 2, "includes_full_mp3": True}
        for track in result["tracks"]:
            assert track["audio"]["embedded_subtitles"]["verified"]
            # Text-mode reads normalize CRLF on Windows and would hide a
            # mismatch between the sidecar's actual bytes and the embedded LRC.
            sidecar = (output / track["lrc"]).read_bytes().decode("utf-8")
            assert "\r" not in sidecar
            assert_tags_match(output / track["mp3"], sidecar)
            assert track["audio"]["sha256"] == file_sha(output / track["mp3"])
        full_lrc = (output / result["lrc"]).read_bytes().decode("utf-8")
        assert "\r" not in full_lrc
        assert_tags_match(output / result["full_mp3"], full_lrc)
        assert result["full_audio"]["embedded_subtitles"]["verified"]
        assert result["full_audio"]["sha256"] == file_sha(output / result["full_mp3"])
        assert result["total_frames"] == sum(record["duration_frames"] for record in records) + RATE
        assert result["tracks"][-1]["duration_frames"] == records[-1]["question_frames"] + RATE * 2
    assert len(spoken) == count
    assert all((file_sha(Path(path)), Path(path).stat().st_mtime_ns) == before for path, before in sources.items())


@pytest.mark.parametrize("failure", ["write", "text", "payload", "decode", "cancel"])
def test_tag_failure_or_cancel_never_replaces_existing_target_or_reports_success(tmp_path, monkeypatch, failure):
    target = tmp_path / "published.mp3"
    old = b"existing published MP3 is preserved"
    target.write_bytes(old)
    original_save = ID3.save
    tagged = False
    def save(self, filething=None, *args, **kwargs):
        nonlocal tagged
        if failure == "write":
            raise OSError("simulated locked/disk-full tag write")
        if failure == "text":
            self.getall("USLT")[0].text = "wrong subtitle"
        result = original_save(self, filething, *args, **kwargs)
        tagged = True
        if failure == "payload":
            with Path(filething).open("ab") as target:
                target.write(b"unexpected payload mutation")
        return result
    monkeypatch.setattr(ID3, "save", save)
    if failure == "decode":
        monkeypatch.setattr(audio, "decoded_stats", lambda *a, **k: {"frames": 1})
    def checkpoint():
        if failure == "cancel" and tagged:
            raise Cancelled()
    with pytest.raises((OSError, ValueError, Cancelled)):
        write_mp3(target, tone(), subtitles=example_subtitles(), check_cancel=checkpoint)
    assert target.read_bytes() == old
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("change", ["lrc", "outside", "time_bool", "time_float", "order"])
def test_inconsistent_subtitle_bundle_fails_without_publishing(tmp_path, change):
    bundle = deepcopy(example_subtitles())
    if change == "lrc":
        bundle["lrc"] += "unmatched content"
    elif change == "outside":
        bundle = build_subtitles("Too late", [{"text": "Later.", "start_frame": RATE * 3, "end_frame": RATE * 4}])
    elif change == "order":
        bundle["events"] = list(reversed(bundle["events"]))
    else:
        bundle["events"][0] = ("Ready?", True if change == "time_bool" else 0.0)
    with pytest.raises(ValueError):
        write_mp3(tmp_path / "invalid.mp3", tone(), subtitles=bundle)
    assert not (tmp_path / "invalid.mp3").exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_export_cannot_mark_collection_verified_when_any_mp3_is_unverified(tmp_path, monkeypatch):
    import app.exporter as exporter
    engine, _ = mock_engine()
    item = QuestionItem(id="q", question="Ready?", answer="")
    record = engine.synthesize_item(item, GenerationSettings(), tmp_path / "cache")
    real_stream = exporter.stream_mp3
    def unverified(*args, **kwargs):
        result = real_stream(*args, **kwargs)
        result.pop("embedded_subtitles")
        return result
    monkeypatch.setattr(exporter, "stream_mp3", unverified)
    output = tmp_path / "export"
    with pytest.raises(ValueError, match="尚未全部校验通过"):
        export_project(output, "Unverified", [record])
    assert not (output / "export.json").exists()
