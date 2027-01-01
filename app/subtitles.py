"""One subtitle timeline for portable LRC and verified MP3 text tags."""
from __future__ import annotations

import hashlib
from pathlib import Path

from .paths import io_path

RATE = 24_000
CLEAR_GAP_THRESHOLD_FRAMES = RATE // 2  # Only emit blank clear events for pauses >= 0.5s or track end.
FORMAT_VERSION = 1
PROFILE = "id3v2.3-uslt-lrc-sylt-v1"
LABEL = "AI 合成学习音频"
MAX_SYLT_MS = 0xFFFFFFFF
COVER_SHA256 = "3d474581ca516764db6a4c916993c2030b8711d5e44b6c6352406b41f6ee89e5"


def cover_artwork() -> dict:
    """Load the small, verified brand cover; image libraries are not required."""
    from .paths import resource_root
    path = resource_root() / "assets/icons/speaking-audio-maker-cover.jpg"
    with path.open("rb") as source:
        data = source.read(96 * 1024 + 1)
    if len(data) > 96 * 1024 or hashlib.sha256(data).hexdigest() != COVER_SHA256:
        raise ValueError("录音封面资源校验失败，请重新安装软件。")
    return {"data": data, "mime": "image/jpeg", "type": 3,
            "sha256": COVER_SHA256, "width": 512, "height": 512}


def _title(value: str) -> str:
    return str(value).replace("\n", " ").replace("\r", " ").replace("]", ")")


def _lrc_text(title: str, events) -> str:
    lines = [f"[ti:{_title(title)}]", f"[ar:{LABEL}]", "[offset:0]"]
    for text, milliseconds in events:
        minutes, remainder = divmod(milliseconds, 60_000)
        seconds, remainder = divmod(remainder, 1_000)
        lines.append(f"[{minutes:02}:{seconds:02}.{remainder // 10:02}]{text}")
    return "\n".join(lines) + "\n"


def build_subtitles(title: str, segments: list[dict]) -> dict:
    """Keep the existing 10-ms LRC precision, with one value per instant.

    Text wins over a clear at the same source frame. If different source frames
    round down to one centisecond, the chronologically last event wins. LRC,
    USLT and SYLT all consume this same resolved sequence.
    """
    if not segments:
        raise ValueError("缺少同步字幕片段。")
    frame_events = {}
    previous_end = 0
    for index, segment in enumerate(segments):
        start, end, text = segment.get("start_frame"), segment.get("end_frame"), segment.get("text")
        if (type(start) is not int or type(end) is not int or not 0 <= start < end
                or start < previous_end or not isinstance(text, str) or not text.strip()):
            raise ValueError("同步字幕片段无效、越界或重叠。")
        is_last = index == len(segments) - 1
        next_start = segments[index + 1].get("start_frame") if not is_last else None
        if is_last or (type(next_start) is int and next_start - end >= CLEAR_GAP_THRESHOLD_FRAMES):
            frame_events[end] = ""
        previous_end = end
    for segment in segments:
        frame_events[segment["start_frame"]] = " ".join(segment["text"].split())
    millisecond_events = {}
    for frame, text in sorted(frame_events.items()):
        milliseconds = (frame * 100 // RATE) * 10
        if milliseconds > MAX_SYLT_MS:
            raise ValueError("同步字幕时长超过 MP3 标签可表示的范围。")
        millisecond_events[milliseconds] = text
    events = [(text, milliseconds) for milliseconds, text in sorted(millisecond_events.items())]
    if ([text for text, milliseconds in events if text]
            != [" ".join(segment["text"].split()) for segment in segments]):
        raise ValueError("同步字幕短于时间精度，无法完整保留文字，请重新生成相关录音。")
    title = _title(title)
    return {"title": title, "events": events, "lrc": _lrc_text(title, events)}


def _validated_events(bundle: dict, duration_frames: int):
    if not isinstance(bundle, dict) or not isinstance(bundle.get("title"), str):
        raise ValueError("同步字幕数据无效。")
    raw = bundle.get("events")
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("同步字幕事件为空。")
    events, previous = [], -1
    for pair in raw:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("同步字幕事件格式无效。")
        text, milliseconds = pair
        if (not isinstance(text, str) or type(milliseconds) is not int
                or not previous < milliseconds <= MAX_SYLT_MS or milliseconds % 10
                or text != " ".join(text.split())):
            raise ValueError("同步字幕文字或时间无效。")
        events.append((text, milliseconds))
        previous = milliseconds
    if (type(duration_frames) is not int or duration_frames <= 0
            or events[-1][1] > duration_frames * 1000 // RATE
            or not any(text for text, milliseconds in events)
            or bundle.get("lrc") != _lrc_text(bundle["title"], events)):
        raise ValueError("同步字幕与音频时长或 LRC 内容不一致。")
    return events


def mpeg_payload_sha256(path: Path, check_cancel=None) -> str:
    """Hash encoder-produced MPEG bytes without loading an MP3 into memory."""
    def checkpoint():
        if check_cancel is not None:
            check_cancel()

    checkpoint()
    with io_path(Path(path)).open("rb") as source:
        source.seek(0, 2)
        size = source.tell()
        source.seek(0)
        header = source.read(10)
        start, end = 0, size
        if header[:3] == b"ID3":
            if len(header) != 10 or header[3] not in (3, 4) or any(value >= 128 for value in header[6:10]):
                raise ValueError("MP3 标签头无效。")
            start = 10 + sum(header[6 + index] << (7 * (3 - index)) for index in range(4))
            if header[3] == 4 and header[5] & 0x10:
                start += 10
        if size >= 128:
            source.seek(-128, 2)
            if source.read(3) == b"TAG":
                end -= 128
        if not 0 <= start < end:
            raise ValueError("MP3 缺少有效音频负载。")
        source.seek(start)
        remaining = end - start
        digest = hashlib.sha256()
        while remaining:
            checkpoint()
            block = source.read(min(1024 * 1024, remaining))
            if not block:
                raise ValueError("MP3 音频负载被截断。")
            digest.update(block)
            remaining -= len(block)
        return digest.hexdigest()


def embed_subtitles(path: Path, bundle: dict, duration_frames: int, check_cancel=None,
                    artwork: dict | None = None) -> dict:
    """Write the confirmed B profile, then verify tags and unchanged MPEG bytes.

    The caller supplies a private temporary MP3 and publishes it only after
    this function and the subsequent decode validation both succeed.
    """
    from mutagen.id3 import APIC, ID3, ID3NoHeaderError, SYLT, USLT

    def checkpoint():
        if check_cancel is not None:
            check_cancel()

    events = _validated_events(bundle, duration_frames)
    expected_sync = [("\n" + text if index and text else text, milliseconds)
                     for index, (text, milliseconds) in enumerate(events)]
    target_path = io_path(Path(path))
    before = mpeg_payload_sha256(target_path, check_cancel)
    checkpoint()
    try:
        tags = ID3(target_path)
    except ID3NoHeaderError:
        tags = ID3()
    tags.delall("USLT")
    tags.delall("SYLT")
    tags.add(USLT(encoding=1, lang="eng", desc="", text=bundle["lrc"]))
    tags.add(SYLT(encoding=1, lang="eng", desc="", format=2, type=1, text=expected_sync))
    if artwork is not None:
        data = artwork.get("data")
        if (not isinstance(data, bytes) or artwork.get("mime") != "image/jpeg"
                or artwork.get("type") != 3 or not data
                or hashlib.sha256(data).hexdigest() != artwork.get("sha256")):
            raise ValueError("录音封面数据无效。")
        tags.delall("APIC")
        tags.add(APIC(encoding=1, mime="image/jpeg", type=3, desc="", data=data))
    tags.update_to_v23()
    tags.save(target_path, v2_version=3, v1=0, padding=lambda info: 0)
    checkpoint()
    readback = ID3(target_path)
    plain, sync = readback.getall("USLT"), readback.getall("SYLT")
    if readback.version != (2, 3, 0) or len(plain) != 1 or len(sync) != 1:
        raise ValueError("MP3 内嵌字幕版本或标签数量校验失败。")
    plain, sync = plain[0], sync[0]
    if (int(plain.encoding) != 1 or int(sync.encoding) != 1
            or plain.lang != "eng" or sync.lang != "eng" or plain.desc != "" or sync.desc != ""
            or plain.text != bundle["lrc"] or sync.format != 2 or sync.type != 1
            or sync.text != expected_sync):
        raise ValueError("MP3 内嵌字幕文字或时间校验失败。")
    if mpeg_payload_sha256(target_path, check_cancel) != before:
        raise ValueError("写入字幕改变了 MP3 音频，请重试导出。")
    result = {"version": FORMAT_VERSION, "profile": PROFILE, "status": "verified", "verified": True,
            "event_count": len(events), "nonempty_count": sum(bool(text) for text, milliseconds in events),
            "id3_version": "2.3.0", "uslt": "lrc", "sylt_format": 2, "sylt_type": 1,
            "audio_payload_unchanged": True}
    if artwork is not None:
        pictures = readback.getall("APIC")
        if (len(pictures) != 1 or pictures[0].mime != "image/jpeg" or int(pictures[0].type) != 3
                or pictures[0].data != artwork["data"]):
            raise ValueError("MP3 内嵌封面校验失败。")
        result["artwork"] = {"verified": True, "mime": "image/jpeg", "type": 3,
                             "sha256": artwork["sha256"], "width": artwork.get("width"),
                             "height": artwork.get("height")}
    return result
