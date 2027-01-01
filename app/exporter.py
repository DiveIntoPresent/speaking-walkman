"""Portable MP3, sentence subtitles, and a safe self-contained local player."""
from __future__ import annotations

import html
import json
from pathlib import Path
import re
import time
import unicodedata
from urllib.parse import quote
import uuid

import numpy as np
import soundfile as sf

from .audio import RATE, stream_mp3
from .domain import ExportOptions
from .engine import Cancelled, render_signature_matches
from .paths import atomic_replace, content_sha, file_sha, io_path, resource_root, safe_child
from .subtitles import FORMAT_VERSION, PROFILE, build_subtitles, cover_artwork

LABEL = "AI 合成学习音频"
SEGMENT_CHARACTER_LIMIT = 9500
MP3_EXPORT_PROFILE = "mp3-export-cover-v1"
_SAY = re.compile(r"\byou\s+should\s+say\s*[:：]?\s*$", re.IGNORECASE)


def _safe_name(value: str, default: str = "学习录音") -> str:
    # Keep exported stems compact so Windows Explorer ZIP extraction stays below MAX_PATH.
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value)).strip(" .")[:48].strip(" .")
    name = name or default
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", name.split(".")[0]):
        name = "_" + name
    return name


def _tokens(text: str):
    text = unicodedata.normalize("NFC", str(text)).replace("’", "'")
    return re.findall(r"\w+(?:'\w+)*|[^\w\s]", text, re.UNICODE)


def _validate(record: dict, number: int, check_cancel=None, progress=None) -> dict:
    # Errors deliberately identify only the item number, never local source paths.
    def fail(message):
        raise ValueError(f"第 {number} 题：{message}")

    duration = record.get("duration_frames")
    if not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
        fail("音频帧数无效")
    mode = record.get("mode", "qa")
    if mode not in {"qa", "questions"}:
        fail("录音模式无效")
    wait_frames = record.get("response_wait_frames", 0)
    if (type(wait_frames) is not int or not 0 <= wait_frames <= RATE * 600
            or wait_frames % RATE):
        fail("等待时长无效")
    if mode == "qa" and wait_frames:
        fail("问答录音不可追加无答案等待")
    if wait_frames and (not record.get("speech_audio_sha256")
                        or not render_signature_matches(record)):
        fail("等待拼接记录无效")
    if "render_signature" in record and not render_signature_matches(record):
        fail("音频拼接签名无效")
    question_frames, answer_frames = record.get("question_frames"), record.get("answer_frames")
    if (not isinstance(question_frames, int) or not isinstance(answer_frames, int)
            or isinstance(question_frames, bool) or isinstance(answer_frames, bool)
            or question_frames <= 0 or answer_frames < 0
            or question_frames + answer_frames > duration):
        fail("问答时长无效")
    if mode == "qa" and answer_frames <= 0:
        fail("答案音频为空")
    if mode == "questions" and (answer_frames != 0 or question_frames + wait_frames != duration):
        fail("纯问题录音包含答案或多余停顿")
    question, answer = str(record.get("question", "")).strip(), str(record.get("answer", "")).strip()
    if not question or (mode == "qa" and not answer):
        fail("问题或答案为空")
    if mode == "questions" and answer:
        fail("纯问题录音不可包含答案")
    cues = record.get("cues") or []
    if not isinstance(cues, list) or not all(isinstance(cue, str) and cue.strip() for cue in cues):
        fail("提示点无效")
    expected_question = question
    if cues:
        expected_question += (" " if _SAY.search(question) else " You should say: ") + " ".join(cues)
    segments = record.get("segments")
    if not isinstance(segments, list) or not segments:
        fail("缺少字幕片段")
    previous_end = 0
    gathered = {"question": [], "answer": []}
    seen_answer = False
    safe_segments = []
    for segment in segments:
        if not isinstance(segment, dict):
            fail("字幕片段格式错误")
        start, end = segment.get("start_frame"), segment.get("end_frame")
        kind, text = segment.get("kind"), str(segment.get("text", "")).strip()
        if (kind not in gathered or not text or not isinstance(start, int) or isinstance(start, bool)
                or not isinstance(end, int) or isinstance(end, bool)
                or not 0 <= start < end <= duration or start < previous_end):
            fail("字幕时间无效、越界或重叠")
        if kind == "question" and (seen_answer or end > question_frames):
            fail("问题字幕超出问题音频范围")
        if kind == "answer":
            if mode == "questions":
                fail("纯问题录音不可包含答案字幕")
            seen_answer = True
            if start < duration - answer_frames:
                fail("答案字幕超出答案音频范围")
        gathered[kind].append(text)
        safe_segments.append({"kind": kind, "text": text, "start_frame": start, "end_frame": end})
        previous_end = end
    if _tokens(" ".join(gathered["question"])) != _tokens(expected_question):
        fail("问题或提示点字幕与原文不一致")
    if _tokens(" ".join(gathered["answer"])) != _tokens(answer):
        fail("答案字幕与原文不一致")
    try:
        track_io = io_path(Path(record["track_path"]))
        source_sha = file_sha(track_io)
        if record.get("audio_sha256") and source_sha != record["audio_sha256"]:
            fail("来源音频已变化，请重新生成")
        info = sf.info(str(track_io))
        if info.samplerate != RATE or info.channels != 1:
            fail("来源音频必须是 24 kHz 单声道 WAV")
        if info.frames != duration:
            fail("实际音频帧数与生成记录不一致")
        count = clipped = 0
        power = 0.0
        with sf.SoundFile(str(track_io), mode="r") as source:
            for block in source.blocks(blocksize=65536, dtype="float32", always_2d=False):
                if check_cancel:
                    check_cancel()
                if not np.isfinite(block).all():
                    fail("音频包含无效采样")
                if wait_frames and count + len(block) > question_frames:
                    if np.count_nonzero(block[max(0, question_frames - count):]):
                        fail("等待部分必须为静音")
                count += len(block)
                power += float(np.sum(block.astype(np.float64) ** 2))
                clipped += int(np.count_nonzero(np.abs(block) >= .999))
                if progress:
                    progress(count)
    except (Cancelled, ValueError):
        raise
    except (OSError, KeyError, TypeError, sf.LibsndfileError):
        fail("无法读取生成的音频")
    if count != duration:
        fail("实际音频帧数与生成记录不一致")
    if power / max(1, count) < 1e-14 or clipped:
        fail("音频为空、削波或包含无效采样")
    return {**record, "mode": mode, "question": question, "answer": answer, "cues": cues,
            "response_wait_frames": wait_frames, "segments": safe_segments, "_export_source_sha256": source_sha}


def _txt(records: list[dict], title: str) -> str:
    lines = [str(title), LABEL, ""]
    for number, record in enumerate(records, 1):
        lines.extend([f"{number}. {record.get('topic') or '未分组'}", "Q: " + record["question"]])
        if record["cues"]:
            if not _SAY.search(record["question"]):
                lines.append("You should say:")
            lines.extend(record["cues"])
        if record.get("mode", "qa") == "qa":
            lines.append("A: " + record["answer"])
        lines.append("")
    return "\n".join(lines)


def _player(title: str, tracks: list[dict], segments: list[dict], full_mp3: str | None = None,
            audio_parts: list[dict] | None = None) -> str:
    catalogue = {"tracks": tracks, "segments": segments}
    if full_mp3:
        catalogue["full_mp3"] = full_mp3
    if audio_parts:
        catalogue["audio_parts"] = audio_parts
    safe_data = json.dumps(catalogue,
                           ensure_ascii=False).replace("&", "\\u0026").replace("<", "\\u003c")
    safe_data = safe_data.replace(">", "\\u003e").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    topic_options = []
    previous = None
    for track in tracks:
        if track["topic"] != previous:
            topic_options.append(f'<option value="{track["start_frame"]}">{html.escape(track["topic"])}</option>')
            previous = track["topic"]
    rows = []
    for index, track in enumerate(tracks):
        rows.append(f'<article data-track-index="{index}"><div class="meta"><span class="track-num">{index + 1:02d}</span>'
                    f'<span class="topic-label">{html.escape(track["topic"])}</span>'
                    f'<span class="part-label">{html.escape("Part " + str(track["part"]) if track["part"] else "未分类")}</span></div>'
                    f'<p class="question-text">{html.escape(track["question"])}</p>'
                    '<p class="search-excerpt" hidden></p>'
                    '<div class="track-actions">'
                    f'<button data-seek="{index}">录音定位</button>'
                    f'<button data-item="{index}">单题播放</button>'
                    f'<span class="track-links"><a href="{quote(track["mp3"], safe="/")}" download>MP3</a> · '
                    f'<a href="{quote(track["lrc"], safe="/")}" download="{html.escape(Path(track["lrc"]).name, quote=True)}">LRC</a> · '
                    f'<a href="{quote(track["txt"], safe="/")}" download="{html.escape(Path(track["txt"]).name, quote=True)}">文字</a></span></div></article>')
    playback_controls = '<button id="full">播放完整录音</button>' if full_mp3 else ''
    if audio_parts:
        part_options = ''.join(f'<option value="{index}">第{part["number"]:04}段 · 第{part["first_number"]}–{part["last_number"]}题'
                               + (' · 超长单题' if part.get('oversized_single_item') else '') + '</option>'
                               for index, part in enumerate(audio_parts))
        playback_controls += '<label class="control-label">分段 <select id="part">' + part_options + '</select></label><button id="parts">播放分段</button>'
    study_controls = (
        '<label class="control-label">倍速 <select id="speed">'
        '<option value="0.75">0.75×</option><option value="1" selected>1.0×</option>'
        '<option value="1.25">1.25×</option><option value="1.5">1.5×</option></select></label>'
        '<button id="rewind-5" type="button">退回 5 秒</button>'
        '<button id="loop-item" type="button" aria-pressed="false">单题循环</button>'
        '<button id="blind-mode" type="button" aria-pressed="false">盲听模式</button>'
    )
    # Embed the same plain-text search helper used by the app so a copied export
    # remains a single offline HTML file, without requesting app resources.
    scripts = []
    for name in ("search.js", "player.js"):
        source = (resource_root() / "app/static" / name).read_text(encoding="utf-8")
        scripts.append(re.sub(r"</script", r"<\\/script", source, flags=re.IGNORECASE))
    return '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>''' + html.escape(title) + '''</title><style>
:root{--ink:#172d2a;--muted:#5c6b5f;--line:#dde4d9;--paper:#fff;--bg:#f5f7f1;--green:#22765d;--green-dark:#185941;--green-pale:#eaf3e9}
*{box-sizing:border-box}body{font-family:"Segoe UI","Microsoft YaHei UI","Microsoft YaHei",system-ui,sans-serif;margin:auto;max-width:960px;padding:24px;color:var(--ink);background:var(--bg);line-height:1.65}
h1{font-size:24px;margin:0 0 6px;letter-spacing:-.02em}.player{position:sticky;top:10px;background:var(--paper);padding:18px 20px;border:1px solid var(--line);border-radius:14px;box-shadow:0 10px 30px #172d2a0d;z-index:2}
.player-controls{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.control-label{display:inline-flex;gap:6px;align-items:center;font-size:13px;color:var(--muted)}
audio{width:100%;margin:12px 0 10px}#lyric{font-size:20px;line-height:1.65;min-height:66px;white-space:pre-wrap;padding:12px 14px;background:#fafcf8;border:1px solid #e7ede3;border-radius:10px;color:#172d2a}#lyric.is-blind{color:var(--muted);font-size:14px;display:flex;align-items:center}
article{padding:18px 20px;margin:12px 0;border-radius:12px;background:var(--paper);border:1px solid var(--line);transition:border-color .15s,background .15s}article.is-active{border-color:var(--green);background:#f4faf4;box-shadow:0 4px 16px #22765d14}
.meta{display:flex;gap:8px;align-items:center;flex-wrap:wrap;color:var(--muted);font-size:13px;margin-bottom:8px}.track-num{color:var(--green);font-weight:700}.topic-label{background:var(--green-pale);color:#2c5d49;padding:2px 8px;border-radius:5px;font-size:12px}.part-label{font-size:12px;color:var(--muted)}
.question-text{font-size:15px;font-weight:550;margin:0 0 12px;overflow-wrap:anywhere}.track-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.track-links{margin-left:auto;font-size:13px;color:var(--muted)}
button,select,input{font:inherit;font-size:13px;padding:7px 11px;border:1px solid #d5dfd0;border-radius:7px;background:#fff;color:var(--ink)}button,select{cursor:pointer}a{color:var(--green);text-decoration:none}a:hover{text-decoration:underline}
button:hover:not(:disabled){background:#f0f6ee;border-color:#98ba9f}button.active{background:var(--green);border-color:var(--green);color:#fff}.note{color:var(--muted);font-size:13px;margin:6px 0 0}
.search{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:18px}.search input{flex:1;min-width:180px}.search-excerpt{color:#425c49;background:#f2f6ed;padding:8px 10px;border-radius:6px;font-size:14px;white-space:pre-wrap;overflow-wrap:anywhere;margin:0 0 12px}
mark{background:#fff0ae;color:inherit;border-radius:2px;padding:0 1px}[hidden]{display:none!important}#search-empty{padding:20px;background:#fff;border:1px solid var(--line);border-radius:12px;margin-top:12px}button:disabled{opacity:.5;cursor:default}
.player-footer{margin:28px 0 8px;padding-top:14px;border-top:1px solid var(--line);font-size:12px;color:var(--muted);display:flex;justify-content:space-between;flex-wrap:wrap;gap:10px}
@media(max-width:640px){body{padding:12px}.player{padding:14px;top:4px}h1{font-size:20px}.search input{flex-basis:100%}.track-links{margin-left:0;width:100%}}</style>
<h1>''' + html.escape(title) + '''</h1><p class="note">AI 合成学习音频 · 本目录可完全离线使用。字幕按实际合成片段同步。</p>
<div class="player"><div class="player-controls"><label class="control-label">话题 <select id="topic"><option value="">跳转话题</option>''' + "".join(topic_options) + '''</select></label>
''' + playback_controls + study_controls + '''</div><audio id="audio" controls preload="metadata"></audio><div id="lyric" aria-live="off"></div><div id="status" class="note"></div></div>
<div class="search" role="search"><label for="track-search">搜索题目</label><input id="track-search" type="search" placeholder="问题、答案、话题或 #题号" autocomplete="off"><button id="clear-search" type="button">清除</button><span id="search-count" class="note" aria-live="polite"></span></div>
<p class="note">多个关键词用空格分开；输入 #18 可定位第 18 题。搜索不会中断播放。</p>
<main><div id="search-empty" hidden>没有找到匹配题目。<button id="empty-clear-search" type="button">清除搜索</button></div>''' + "".join(rows) + '''</main>
<footer class="player-footer"><span>由「口语随身听制作器」免费开源制作</span><span>练习，按照自己的节奏来。</span></footer>
<script id="catalogue" type="application/json">''' + safe_data + '''</script><script>''' + "</script><script>".join(scripts) + '''</script></html>'''


def _layout(records: list[dict]):
    """One global, frame-accurate timeline shared by every export layout."""
    tracks, timeline, cursor = [], [], 0
    for index, record in enumerate(records):
        if index and not records[index - 1].get("response_wait_frames", 0):
            cursor += RATE
        tracks.append({"id": str(record.get("id", index + 1)), "number": index + 1,
                       "mode": record.get("mode", "qa"), "topic": str(record.get("topic") or "未分组"),
                       "part": record.get("part"), "question": record["question"], "cues": record.get("cues") or [],
                       "answer": record["answer"], "start_frame": cursor, "duration_frames": record["duration_frames"],
                       "start_seconds": cursor / RATE, "duration_seconds": record["duration_frames"] / RATE,
                       "response_wait_frames": record.get("response_wait_frames", 0),
                       **{name: record.get(name) for name in ("render_signature", "voice_question", "voice_answer",
                                                            "model_signature", "execution_profile")}})
        timeline.extend({**segment, "start_frame": cursor + segment["start_frame"],
                         "end_frame": cursor + segment["end_frame"], "track": index}
                        for segment in record["segments"])
        cursor += record["duration_frames"]
    return tracks, timeline, cursor


def plan_audio_parts(records: list[dict]) -> list[dict]:
    """Plan complete items using their exact final, locally rebased LRC text."""
    tracks, timeline, total = _layout(records)
    grouped = [[] for _ in records]
    for segment in timeline:
        grouped[segment["track"]].append(segment)
    parts, first = [], 0
    while first < len(records):
        number = len(parts) + 1
        title = f"第{number:04}段"
        start = tracks[first]["start_frame"]
        local, chosen = [], None
        for stop in range(first + 1, len(records) + 1):
            local.extend({**segment, "start_frame": segment["start_frame"] - start,
                          "end_frame": segment["end_frame"] - start} for segment in grouped[stop - 1])
            bundle = build_subtitles(title, local)
            over = len(bundle["lrc"]) > SEGMENT_CHARACTER_LIMIT
            if over and stop > first + 1:
                break
            end = tracks[stop]["start_frame"] if stop < len(records) else total
            chosen = {"number": number, "title": title, "first_number": first + 1, "last_number": stop,
                      "item_ids": [row["id"] for row in tracks[first:stop]], "global_start_frame": start,
                      "duration_frames": end - start, "duration_seconds": (end - start) / RATE,
                      "subtitle_characters": len(bundle["lrc"]), "oversized_single_item": over,
                      "_subtitles": bundle, "_first_index": first, "_stop_index": stop}
            if over:
                break
        if chosen is None:
            raise ValueError("无法建立完整题目的分段计划。")
        parts.append(chosen)
        first = chosen["_stop_index"]
    return parts


def _audio_chunks(records, first, stop, checkpoint, *, trailing_gap=False):
    """A part starts at its first question; its next-boundary gap stays at end."""
    for index in range(first, stop):
        checkpoint()
        if index > first and not records[index - 1].get("response_wait_frames", 0):
            yield np.zeros(RATE, dtype=np.float32)
        with sf.SoundFile(str(io_path(Path(records[index]["track_path"]))), mode="r") as source:
            for block in source.blocks(blocksize=65536, dtype="float32", always_2d=False):
                checkpoint()
                yield block
    if trailing_gap and stop < len(records) and not records[stop - 1].get("response_wait_frames", 0):
        checkpoint()
        yield np.zeros(RATE, dtype=np.float32)


def _export_signature(records, subtitles, title, artwork, *, trailing_gap=False):
    return content_sha({"profile": MP3_EXPORT_PROFILE, "rate": RATE, "bit_rate": 128000,
                        "title": title, "lrc": subtitles["lrc"], "subtitle_profile": PROFILE,
                        "cover_sha256": artwork["sha256"], "trailing_gap": trailing_gap,
                        "sources": [{"wav_sha256": row["_export_source_sha256"],
                                     "frames": row["duration_frames"],
                                     "response_wait_frames": row["response_wait_frames"]} for row in records]})


def _reuse_manifest(directory):
    if directory is None:
        return None, {}
    root = Path(directory).resolve()
    try:
        with io_path(root / "export.json").open("r", encoding="utf-8") as source:
            manifest = json.load(source)
        if not isinstance(manifest, dict):
            return None, {}
        return root, manifest
    except (OSError, ValueError, TypeError):
        return None, {}


def _reuse_mp3(root, candidate, target, signature, bundle, frames, artwork, checkpoint):
    """Copy only a previously verified, exact-signature file; never trust a path."""
    if root is None or not isinstance(candidate, dict):
        return None
    stats = candidate.get("audio")
    if (not isinstance(stats, dict) or stats.get("export_signature") != signature
            or stats.get("frames") != frames or not stats.get("embedded_subtitles", {}).get("verified")
            or stats.get("embedded_artwork", {}).get("sha256") != artwork["sha256"]):
        return None
    try:
        from mutagen import MutagenError
        from mutagen.id3 import ID3
        source = safe_child(root, candidate["mp3"])
        source_io = io_path(source)
        if source == target.resolve() or source_io.stat().st_size != stats.get("bytes") or file_sha(source_io) != stats.get("sha256"):
            return None
        tags = ID3(source_io)
        uslt, sylt, apic = tags.getall("USLT"), tags.getall("SYLT"), tags.getall("APIC")
        expected = [("\n" + text if index and text else text, milliseconds)
                    for index, (text, milliseconds) in enumerate(bundle["events"])]
        if (tags.version != (2, 3, 0) or len(uslt) != 1 or len(sylt) != 1 or len(apic) != 1
                or uslt[0].text != bundle["lrc"] or sylt[0].text != expected or apic[0].data != artwork["data"]
                or int(uslt[0].encoding) != 1 or int(sylt[0].encoding) != 1
                or uslt[0].lang != "eng" or sylt[0].lang != "eng" or uslt[0].desc != "" or sylt[0].desc != ""
                or sylt[0].format != 2 or sylt[0].type != 1
                or apic[0].mime != "image/jpeg" or int(apic[0].type) != 3):
            return None
    except (OSError, ValueError, KeyError, TypeError, MutagenError):
        return None
    io_path(target.parent).mkdir(parents=True, exist_ok=True)
    temporary = target.with_name("r" + uuid.uuid4().hex[:8] + ".tmp")
    try:
        with source_io.open("rb") as incoming, io_path(temporary).open("wb") as outgoing:
            for block in iter(lambda: incoming.read(1024 * 1024), b""):
                checkpoint()
                outgoing.write(block)
        if file_sha(temporary) != stats["sha256"]:
            raise ValueError("复用 MP3 的文件校验失败。")
        atomic_replace(temporary, target)
    finally:
        try:
            io_path(temporary).unlink(missing_ok=True)
        except OSError:
            pass
    return {**stats, "cache_reused": True}


def export_project(output_dir: Path, project_name: str, records: list[dict], check_cancel=None, progress=None,
                   *, export_options=None, reuse_export_dir=None) -> dict:
    """Validate once, then publish the requested layouts from the same WAVs."""
    if not records or len(records) > 1000:
        raise ValueError("没有可导出的题目" if not records else "每个项目最多导出 1000 题")
    options = ExportOptions.legacy() if export_options is None else ExportOptions.model_validate(export_options)
    def checkpoint():
        if check_cancel:
            check_cancel()
    reused_stages = set()
    last_report = {"stage": None, "at": 0.}
    def report(stage, done, total):
        if progress is None:
            return
        current = time.monotonic()
        if stage != last_report["stage"] or done >= total or current - last_report["at"] >= .25:
            last_report.update(stage=stage, at=current)
            progress({"stage": stage, "done": done, "total": total, "unit": "frames",
                      "cache_reused": stage in reused_stages})
    total_frames = sum(row["duration_frames"] for row in records if type(row.get("duration_frames")) is int and row["duration_frames"] > 0)
    report("export_validate", 0, total_frames)
    checked, validated = [], 0
    for number, row in enumerate(records, 1):
        checkpoint()
        checked.append(_validate(row, number, checkpoint,
                                 lambda count: report("export_validate", min(total_frames - 1, validated + count), total_frames)))
        validated += row["duration_frames"]
    report("export_validate", total_frames, total_frames)
    records = checked
    tracks, timeline, cursor = _layout(records)
    parts = plan_audio_parts(records) if options.include_segments else []
    artwork = cover_artwork()
    output_dir = Path(output_dir)
    stem = _safe_name(project_name) + "_AI合成学习音频"
    full_mp3, full_lrc, full_txt = stem + ".mp3", stem + ".lrc", stem + ".txt"
    files = [full_txt, "index.html", "export.json"]
    for number, track in enumerate(tracks, 1):
        basename = f"{number:04}_" + _safe_name(track["id"])
        track.update({suffix: f"tracks/{basename}.{suffix}" for suffix in ("mp3", "lrc", "txt")})
        files.extend(track[suffix] for suffix in ("mp3", "lrc", "txt"))
    for part in parts:
        basename = f"parts/{stem}_第{part['number']:04}段"
        part.update({suffix: basename + "." + suffix for suffix in ("mp3", "lrc", "txt")})
        files.extend(part[suffix] for suffix in ("mp3", "lrc", "txt"))
        for index in range(part["_first_index"], part["_stop_index"]):
            tracks[index].update(audio_part_index=part["number"] - 1,
                                 part_start_frame=tracks[index]["start_frame"] - part["global_start_frame"])
    if options.include_full:
        files.extend([full_mp3, full_lrc])
    source_paths = {Path(row["track_path"]).resolve() for row in records}
    if any((output_dir / name).resolve() in source_paths for name in files):
        raise ValueError("导出目标与来源音频重叠，请选择独立目录")
    io_path(output_dir).mkdir(parents=True, exist_ok=True)
    reuse_root, reuse = _reuse_manifest(reuse_export_dir)
    old_tracks = {row.get("id"): row for row in reuse.get("tracks", []) if isinstance(row, dict)}
    old_parts = {row.get("number"): row for row in reuse.get("audio_parts", []) if isinstance(row, dict)}
    reused_count = 0
    def encode(name, title, bundle, first, stop, frames, stage, base, total, candidate=None, trailing_gap=False):
        nonlocal reused_count
        signature = _export_signature(records[first:stop], bundle, title, artwork, trailing_gap=trailing_gap)
        stats = _reuse_mp3(reuse_root, candidate, output_dir / name, signature, bundle, frames, artwork, checkpoint)
        if stats is None:
            stats = stream_mp3(output_dir / name, _audio_chunks(records, first, stop, checkpoint, trailing_gap=trailing_gap),
                               title=title, subtitles=bundle, artwork=artwork, check_cancel=checkpoint,
                               progress=lambda phase, count: report(stage, min(total - 1, base + count +
                                   (frames if phase == "verify" else 0)), total))
            stats.update(export_signature=signature, cache_reused=False)
        else:
            reused_count += 1
            reused_stages.add(stage)
        if stats["frames"] != frames:
            raise ValueError("导出音频时长与字幕时间轴不一致")
        if (not stats.get("embedded_subtitles", {}).get("verified")
                or not stats.get("embedded_artwork", {}).get("verified")):
            raise ValueError("MP3 内嵌字幕或封面尚未全部校验通过。")
        report(stage, base + 2 * frames, total)
        return stats
    report("export_tracks", 0, 2 * total_frames)
    encoded = 0
    for index, (record, track) in enumerate(zip(records, tracks)):
        checkpoint()
        bundle = build_subtitles(project_name, record["segments"])
        track["audio"] = encode(track["mp3"], f"{project_name} · {index + 1} · {LABEL}", bundle,
                                index, index + 1, record["duration_frames"], "export_tracks", encoded,
                                2 * total_frames, old_tracks.get(track["id"]))
        encoded += 2 * record["duration_frames"]
        io_path(output_dir / track["lrc"]).write_text(bundle["lrc"], encoding="utf-8", newline="\n")
        io_path(output_dir / track["txt"]).write_text(_txt([record], project_name), encoding="utf-8")
    report("export_tracks", 2 * total_frames, 2 * total_frames)
    if parts:
        part_total = 2 * sum(part["duration_frames"] for part in parts)
        report("export_segments", 0, part_total)
        encoded = 0
        for part in parts:
            checkpoint()
            first, stop, bundle = part["_first_index"], part["_stop_index"], part["_subtitles"]
            part["audio"] = encode(part["mp3"], f"{project_name} · 第{part['number']:04}段 · {LABEL}", bundle,
                                   first, stop, part["duration_frames"], "export_segments", encoded,
                                   part_total, old_parts.get(part["number"]), trailing_gap=stop < len(records))
            encoded += 2 * part["duration_frames"]
            io_path(output_dir / part["lrc"]).write_text(bundle["lrc"], encoding="utf-8", newline="\n")
            io_path(output_dir / part["txt"]).write_text(_txt(records[first:stop], project_name), encoding="utf-8")
            if (len(bundle["lrc"]) != part["subtitle_characters"]
                    or (not part["oversized_single_item"] and part["subtitle_characters"] > SEGMENT_CHARACTER_LIMIT)):
                raise ValueError("分段内嵌字幕长度校验失败。")
            for key in ("_first_index", "_stop_index", "_subtitles"):
                del part[key]
        report("export_segments", part_total, part_total)
    full_stats = None
    if options.include_full:
        full_bundle = build_subtitles(project_name, timeline)
        report("export_full", 0, 2 * cursor)
        full_stats = encode(full_mp3, f"{project_name} · {LABEL}", full_bundle, 0, len(records), cursor,
                            "export_full", 0, 2 * cursor,
                            {"mp3": reuse.get("full_mp3"), "audio": reuse.get("full_audio")})
        io_path(output_dir / full_lrc).write_text(full_bundle["lrc"], encoding="utf-8", newline="\n")
        report("export_full", 2 * cursor, 2 * cursor)
    io_path(output_dir / full_txt).write_text(_txt(records, project_name), encoding="utf-8")
    io_path(output_dir / "index.html").write_text(_player(project_name, tracks, timeline,
                                                 full_mp3 if options.include_full else None, parts), encoding="utf-8")
    warnings = [{"number": part["number"], "item_id": part["item_ids"][0],
                 "first_number": part["first_number"], "subtitle_characters": part["subtitle_characters"],
                 "message": "超长单题，音乐播放器可能无法显示字幕。"}
                for part in parts if part["oversized_single_item"]]
    result = {"directory": ".", "mode": "auto", "files": files, "txt": full_txt, "index": "index.html",
              "total_frames": cursor, "total_seconds": cursor / RATE, "tracks": tracks, "audio_parts": parts,
              "export_options": options.model_dump(), "warnings": warnings,
              "segment_character_limit": SEGMENT_CHARACTER_LIMIT,
              "validation": {"status": "passed", "track_count": len(records), "segment_count": len(timeline),
                             "text_coverage": True, "monotonic_timestamps": True, "exact_decoded_frames": True,
                             "audio_part_count": len(parts), "oversized_single_item_count": len(warnings),
                             "automatic_checks_are_not_pronunciation_certification": True},
              "label": LABEL, "mp3_export_profile": MP3_EXPORT_PROFILE, "reused_mp3_count": reused_count,
              "embedded_subtitles": {"version": FORMAT_VERSION, "profile": PROFILE, "status": "verified",
                                     "verified": True, "track_count": len(tracks), "includes_full_mp3": options.include_full}}
    if full_stats is not None:
        result.update(full_mp3=full_mp3, lrc=full_lrc, full_audio=full_stats)
    checkpoint()
    io_path(output_dir / "export.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result
