"""Requested layouts share speech, exact subtitle limits, and one PCM timeline."""
from copy import deepcopy
import json
from pathlib import Path
import re

import numpy as np
import pytest
from mutagen.id3 import ID3
from pydantic import ValidationError

from app.audio import RATE
from app.domain import GenerationSettings, QuestionItem
from app.engine import Cancelled
from app.exporter import export_project, plan_audio_parts
from app.paths import file_sha
from app.subtitles import COVER_SHA256, build_subtitles
from test_audio_export import record
from test_engine import mock_engine


def options(full=False, segments=True):
    return {"include_full": full, "include_segments": segments}


def exact_record(tmp_path, characters, key="exact"):
    item = record(tmp_path, key, "x")
    overhead = len(build_subtitles("第0001段", item["segments"])["lrc"]) - 1
    item["question"] = "x" * (characters - overhead)
    item["segments"][0]["text"] = item["question"]
    return item


@pytest.mark.parametrize("full,segments", [(True, False), (False, True), (True, True)])
def test_requested_files_cover_and_links(tmp_path, full, segments):
    items = [record(tmp_path, "first"), record(tmp_path, "last")]
    output = tmp_path / "out"
    result = export_project(output, "中文 #100%", items, export_options=options(full, segments))
    assert ("full_mp3" in result) == full
    assert ("lrc" in result) == full
    assert ("full_audio" in result) == full
    assert bool(result["audio_parts"]) == segments
    assert result["export_options"] == options(full, segments)
    assert (output / result["txt"]).is_file()
    assert len(result["tracks"]) == 2
    html = (output / "index.html").read_text("utf-8")
    assert ('id="full"' in html) == full
    assert ('id="parts"' in html) == segments
    data = json.loads(re.search(r'<script id="catalogue" type="application/json">(.*?)</script>', html, re.S)[1])
    assert ("full_mp3" in data) == full
    assert bool(data.get("audio_parts")) == segments
    for name in result["files"]:
        assert (output / name).is_file()
        if name.endswith(".mp3"):
            tags = ID3(output / name)
            assert len(tags.getall("APIC")) == 1
            image = tags.getall("APIC")[0]
            import hashlib
            assert hashlib.sha256(image.data).hexdigest() == COVER_SHA256
            assert image.mime == "image/jpeg" and int(image.type) == 3
            uslt, = tags.getall("USLT")
            assert uslt.text == (output / name).with_suffix(".lrc").read_text("utf-8")


def test_no_layout_is_rejected_before_writing(tmp_path):
    with pytest.raises(ValidationError):
        export_project(tmp_path / "no", "No", [record(tmp_path)], export_options=options(False, False))
    assert not (tmp_path / "no").exists()


def test_exact_limit_accepted_and_next_whole_question_goes_to_next_part(tmp_path):
    items = [exact_record(tmp_path, 9500), record(tmp_path, "second")]
    result = export_project(tmp_path / "out", "A long title " * 30, items, export_options=options())
    assert [part["item_ids"] for part in result["audio_parts"]] == [["exact"], ["second"]]
    first, second = result["audio_parts"]
    assert first["subtitle_characters"] == 9500
    assert not first["oversized_single_item"]
    assert first["duration_frames"] == items[0]["duration_frames"] + RATE
    assert second["global_start_frame"] == first["duration_frames"]
    assert sum(part["duration_frames"] for part in result["audio_parts"]) == result["total_frames"]
    assert [row["part_start_frame"] for row in result["tracks"]] == [0, 0]
    for part in result["audio_parts"]:
        text = (tmp_path / "out" / part["lrc"]).read_text("utf-8")
        assert len(text) == part["subtitle_characters"] <= 9500
        assert text.startswith("[ti:第") and "[00:00.00]" in text


def test_oversize_single_item_preserved_and_reported_without_blocking_others(tmp_path):
    records = [record(tmp_path, "before"), exact_record(tmp_path, 9501), record(tmp_path, "after")]
    result = export_project(tmp_path / "out", "Oversize", records, export_options=options())
    assert [part["item_ids"] for part in result["audio_parts"]] == [["before"], ["exact"], ["after"]]
    assert [part["oversized_single_item"] for part in result["audio_parts"]] == [False, True, False]
    assert result["warnings"][0]["item_id"] == "exact"
    assert result["warnings"][0]["subtitle_characters"] == 9501
    assert "超长单题" in result["warnings"][0]["message"]
    assert result["validation"]["oversized_single_item_count"] == 1


def test_frame_identity_across_part_boundaries_and_unanswered_waits(tmp_path):
    engine, _ = mock_engine()
    settings = GenerationSettings(unanswered_pause_seconds={"part2": 2})
    items = [QuestionItem(id="wait", part=2, question="x" * 9440, answer=""),
             QuestionItem(id="qa", question="Ready?", answer="Yes, I am.")]
    records = [engine.synthesize_item(item, settings, tmp_path / "cache" / item.id) for item in items]
    parts = plan_audio_parts(records)
    assert len(parts) == 2
    assert parts[0]["duration_frames"] == records[0]["duration_frames"]
    assert parts[1]["global_start_frame"] == parts[0]["duration_frames"]
    # Capture the actual input PCM, not the lossy MP3 decode, to verify no
    # duplicated/omitted samples or inserted gaps between the two layouts.
    import app.exporter as exporter
    original = exporter.stream_mp3
    pcm = {}
    def capture(path, chunks, **kwargs):
        blocks = list(chunks)
        pcm[str(path)] = np.concatenate(blocks)
        return original(path, iter(blocks), **kwargs)
    from unittest.mock import patch
    with patch.object(exporter, "stream_mp3", capture):
        result = export_project(tmp_path / "out", "Wait", records, export_options=options(True, True))
    combined = np.concatenate([pcm[str(tmp_path / "out" / part["mp3"])] for part in result["audio_parts"]])
    assert np.array_equal(combined, pcm[str(tmp_path / "out" / result["full_mp3"])])
    assert len(combined) == result["total_frames"]


def test_matching_mp3_reused_and_only_changed_track_part_and_full_reencoded(tmp_path, monkeypatch):
    import app.exporter as exporter
    records = [record(tmp_path, str(index), "Q" * 6000) for index in range(3)]
    before = {row["track_path"]: (file_sha(Path(row["track_path"])), Path(row["track_path"]).stat().st_mtime_ns)
              for row in records}
    first = export_project(tmp_path / "first", "Reuse", records, export_options=options(True, True))
    assert len(first["audio_parts"]) == 3
    original = exporter.stream_mp3
    calls = []
    def counted(path, *args, **kwargs):
        calls.append(str(path))
        return original(path, *args, **kwargs)
    monkeypatch.setattr(exporter, "stream_mp3", counted)
    progress = []
    second = export_project(tmp_path / "second", "Reuse", records, export_options=options(True, True),
                            reuse_export_dir=tmp_path / "first", progress=progress.append)
    assert not calls and second["reused_mp3_count"] == 7
    for stage in ("export_tracks", "export_segments", "export_full"):
        rows = [row for row in progress if row["stage"] == stage]
        assert not rows[0]["cache_reused"] and rows[-1]["cache_reused"]
        once_reused = False
        for row in rows:
            if row["cache_reused"]:
                once_reused = True
            if once_reused:
                assert row["cache_reused"]
    assert not any(row["cache_reused"] for row in progress if row["stage"] == "export_validate")
    changed = deepcopy(records)
    changed[1]["question"] = "R" + changed[1]["question"][1:]
    changed[1]["segments"][0]["text"] = changed[1]["question"]
    third = export_project(tmp_path / "third", "Reuse", changed, export_options=options(True, True),
                           reuse_export_dir=tmp_path / "second")
    assert len(calls) == 3 and third["reused_mp3_count"] == 4
    assert all((file_sha(Path(path)), Path(path).stat().st_mtime_ns) == info for path, info in before.items())


def test_cancel_during_segment_export_keeps_source_and_has_no_published_manifest(tmp_path):
    item = record(tmp_path)
    old = file_sha(Path(item["track_path"]))
    def progress(event):
        if event["stage"] == "export_segments":
            raise Cancelled()
    with pytest.raises(Cancelled):
        export_project(tmp_path / "out", "Cancel", [item], export_options=options(), progress=progress)
    assert not (tmp_path / "out/export.json").exists()
    assert file_sha(Path(item["track_path"])) == old


def test_counting_uses_final_unicode_lrc_and_long_local_timestamps(tmp_path):
    item = exact_record(tmp_path, 9500)
    item["question"] = "😀" + item["question"][1:]
    item["segments"][0]["text"] = item["question"]
    part, = plan_audio_parts([item])
    assert len(part["_subtitles"]["lrc"]) == 9500
    assert len(part["_subtitles"]["lrc"].encode("utf-8")) > 9500
    assert not part["oversized_single_item"]
    # No huge audio is allocated: planning must account for timestamp width
    # from actual local frame positions, including a >99-minute waiting span.
    item["segments"][-1]["start_frame"] = 6000 * RATE
    item["segments"][-1]["end_frame"] = 6001 * RATE
    item["duration_frames"] = 6001 * RATE
    long, = plan_audio_parts([item])
    assert "[100:00.00]" in long["_subtitles"]["lrc"]
    assert long["subtitle_characters"] == len(long["_subtitles"]["lrc"]) > 9500
    assert long["oversized_single_item"]
