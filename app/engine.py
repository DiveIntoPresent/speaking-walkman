"""Local CPU ONNX synthesis with measurements of actual generated speech."""
from __future__ import annotations

import ctypes
import gc
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import tempfile
import time
import uuid

from .paths import atomic_replace, content_sha, file_sha, io_path, read_json, resource_root
from .domain import effective_settings, unanswered_wait_seconds
from .estimation import cpu_profile, detect_execution_profile
from .spoken_text import LEGACY_SPOKEN_TEXT_VERSION, SPOKEN_TEXT_VERSION, SUPPORTED_SPOKEN_TEXT_VERSIONS, spoken_text

_LOGGER = logging.getLogger(__name__)

RATE = 24000
PREVIEW_CLIP_BYTES = 8 * 1_048_576
PIPELINE_VERSION = "onnx-sentence-v1"
RENDER_VERSION = "response-wait-v1"
IDLE_UNLOAD_SECONDS = 300.0
_io_path = io_path


class Cancelled(Exception):
    pass


def execution_profile(value: dict | None = None) -> dict:
    """Resolve active execution profile. Legacy DirectML choices are ignored.

    Explicit ``force_cpu=True`` always selects CPU (used after a GPU fallback).
    Otherwise auto-detects NVIDIA CUDA if available, falling back to CPU.
    """
    if isinstance(value, dict) and value.get("force_cpu"):
        return {**cpu_profile(), "force_cpu": True}
    return detect_execution_profile(allow_gpu=True)


def audio_settings(settings) -> dict:
    """Only spoken settings affect a cache key; keep legacy QA keys usable."""
    from .domain import GenerationSettings
    settings = GenerationSettings.model_validate(settings) if isinstance(settings, dict) else settings
    values = settings.model_dump()
    # Response waits are composed after synthesis, retaining every existing TTS key.
    values.pop("unanswered_pause_seconds", None)
    if settings.mode == "qa":
        values.pop("mode", None)
    elif settings.mode == "questions":
        values.pop("answer_voice", None)
        values.pop("pause_seconds", None)
    return values


def _spoken_processing_marker(item, settings, spoken_text_version):
    """Change keys only where the actual new model input differs from legacy.

    The model/voice signature deliberately remains stable. A manual rule that
    already supplied the desired words therefore keeps its exact old cache.
    """
    from .limits import make_prompt
    if spoken_text_version not in SUPPORTED_SPOKEN_TEXT_VERSIONS:
        raise ValueError("不支持的朗读文本规则版本。")
    settings = effective_settings(item, settings)
    texts = [make_prompt(item)] + ([item.answer] if settings.mode == "qa" else [])
    if spoken_text_version == LEGACY_SPOKEN_TEXT_VERSION:
        return None
    if not any(ch in text for text in texts for ch in ("/", ":", ".")):
        return None
    current = [[spoken_text(chunk, item.pronunciations, version=spoken_text_version)
                for chunk in inference_chunks(text, spoken_text_version=spoken_text_version)] for text in texts]
    legacy = [[spoken_text(chunk, item.pronunciations, version=LEGACY_SPOKEN_TEXT_VERSION)
               for chunk in sentence_chunks(text)] for text in texts]
    if current != legacy:
        return {"version": spoken_text_version, "chunks": current}
    return None


def synthesis_signature(item, settings, *, spoken_text_version=SPOKEN_TEXT_VERSION) -> str:
    settings = effective_settings(item, settings)
    content = {"question": item.question, "cues": item.cues,
               "answer": item.answer if settings.mode == "qa" else "",
               "pronunciations": item.pronunciations, "settings": audio_settings(settings)}
    marker = _spoken_processing_marker(item, settings, spoken_text_version)
    if marker is not None:
        content["spoken_processing"] = marker
    return content_sha(content)


def model_signature(config: dict) -> str:
    return content_sha({"model": config.get("sha256") or file_sha(Path(config["model_path"])),
                        "voices": config.get("voices_sha256"), "pipeline": PIPELINE_VERSION})


def cache_key(item, settings, config: dict, *, spoken_text_version=SPOKEN_TEXT_VERSION) -> str:
    settings = effective_settings(item, settings)
    content = {key: value for key, value in item.model_dump().items()
               if key not in {"source_lines", "topic", "part"}}
    if settings.mode == "questions":
        content["answer"] = ""
    key = {"item": content, "settings": audio_settings(settings),
           "model": config.get("sha256"), "voices": config.get("voices_sha256"),
           "pipeline": PIPELINE_VERSION}
    marker = _spoken_processing_marker(item, settings, spoken_text_version)
    if marker is not None:
        key["spoken_processing"] = marker
    return content_sha(key)


def speech_record_matches(record: dict, item, settings, expected_model: str | None = None, *,
                          spoken_text_version=SPOKEN_TEXT_VERSION) -> bool:
    """Compare the spoken source only, independently of positional ID or response wait."""
    settings = effective_settings(item, settings)
    return (record.get("mode", "qa") == settings.mode
            and record.get("question") == item.question
            and record.get("cues", []) == item.cues
            and record.get("answer", "") == (item.answer if settings.mode == "qa" else "")
            and record.get("input_signature") == synthesis_signature(
                item, settings, spoken_text_version=spoken_text_version)
            and (expected_model is None or record.get("model_signature") == expected_model))


def read_speech_cache(destination: Path, item, settings, expected_model: str | None = None,
                      config: dict | None = None) -> dict | None:
    """Validate a speech cache without loading ONNX, eSpeak or model weights."""
    destination = Path(destination)
    actual = effective_settings(item, settings)
    if config is not None and expected_model is None:
        expected_model = model_signature(config)
    candidates = [(destination, actual)]
    if config is not None and actual.mode == "qa":
        # Keep the existing cache/signature format. There are only three legal
        # QA pauses, so older immutable caches can be located without an index,
        # migration, or an expensive directory scan.
        for pause in (1, 3, 5):
            if pause == actual.pause_seconds:
                continue
            source_settings = actual.model_copy(update={"pause_seconds": pause})
            candidates.append((destination.parent / cache_key(item, source_settings, config), source_settings))
    for candidate, source_settings in candidates:
        record_path, path = candidate / "record.json", candidate / "track.wav"
        if not io_path(record_path).is_file():
            continue
        try:
            old = read_json(record_path)
            if (speech_record_matches(old, item, source_settings, expected_model)
                    and old.get("audio_sha256") == file_sha(path)):
                restored = {**old, "id": item.id, "topic": item.topic, "part": item.part, "track_path": str(path)}
                if candidate != destination:
                    q, a, duration = (old.get(key) for key in ("question_frames", "answer_frames", "duration_frames"))
                    if (any(type(value) is not int for value in (q, a, duration)) or q <= 0 or a <= 0
                            or duration != q + a + source_settings.pause_seconds * RATE
                            or old.get("response_wait_frames", 0)):
                        continue
                    restored["_qa_source_pause_seconds"] = source_settings.pause_seconds
                return restored
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    return None


def recompose_qa_pause(record: dict, item, settings, destination: Path, cancel=None) -> dict:
    """Rebuild only a QA gap, copying already-processed speech bit for bit.

    Source WAV/JSON files are immutable. The destination uses the existing cache
    key for the requested pause, so both old and new software can read it. This
    helper is called only after a read-only alternative-cache lookup succeeded.
    """
    source_pause = record.get("_qa_source_pause_seconds")
    if source_pause is None:
        return record
    import math
    import numpy as np
    import soundfile as sf
    from .paths import atomic_json

    started = time.perf_counter()
    actual = effective_settings(item, settings)
    if actual.mode != "qa" or type(source_pause) is not int or source_pause not in (1, 3, 5):
        raise ValueError("问答停顿缓存记录无效。")
    source_settings = actual.model_copy(update={"pause_seconds": source_pause})
    if not speech_record_matches(record, item, source_settings):
        raise ValueError("问答语音缓存与当前内容不一致。")

    def checkpoint():
        if cancel is not None and cancel.is_set():
            raise Cancelled()

    checkpoint()
    source = Path(record["track_path"])
    destination = Path(destination)
    target, target_record = destination / "track.wav", destination / "record.json"
    if source.resolve() == target.resolve():
        raise ValueError("停顿拼接不能覆盖来源语音。")
    if file_sha(_io_path(source)) != record.get("audio_sha256"):
        raise ValueError("来源语音缓存已变化，请重新生成。")
    q, a, duration = (record.get(key) for key in ("question_frames", "answer_frames", "duration_frames"))
    if (any(type(value) is not int for value in (q, a, duration)) or q <= 0 or a <= 0
            or duration != q + a + source_pause * RATE):
        raise ValueError("来源问答音频时长无效。")
    info = sf.info(str(_io_path(source)))
    if info.samplerate != RATE or info.channels != 1 or info.frames != duration:
        raise ValueError("来源问答音频格式或时长无效。")
    pause_frames = actual.pause_seconds * RATE
    delta = pause_frames - source_pause * RATE
    segments = []
    for segment in record["segments"]:
        if segment["kind"] == "answer":
            if not q + source_pause * RATE <= segment["start_frame"] < segment["end_frame"] <= duration:
                raise ValueError("来源答案字幕时间无效。")
            segment = {**segment, "start_frame": segment["start_frame"] + delta,
                       "end_frame": segment["end_frame"] + delta}
        elif segment["kind"] != "question" or not 0 <= segment["start_frame"] < segment["end_frame"] <= q:
            raise ValueError("来源问题字幕时间无效。")
        segments.append(dict(segment))
    _io_path(destination).mkdir(parents=True, exist_ok=True)
    temporary = _io_path(target.with_name("q" + uuid.uuid4().hex[:8] + ".tmp"))
    published = committed_audio = False
    count = clipped = 0
    power = peak = 0.0
    target_existed = _io_path(target).exists()
    try:
        with sf.SoundFile(str(_io_path(source)), mode="r") as original, sf.SoundFile(
                str(temporary), mode="w", samplerate=RATE, channels=1, subtype="FLOAT", format="WAV") as output:
            def copy_frames(frames):
                nonlocal count, clipped, power, peak
                remaining = frames
                while remaining:
                    checkpoint()
                    block = original.read(min(remaining, 65536), dtype="float32", always_2d=False)
                    if not len(block) or not np.isfinite(block).all():
                        raise ValueError("来源语音为空、截断或包含无效采样。")
                    count += len(block)
                    power += float(np.sum(block.astype(np.float64) ** 2))
                    peak = max(peak, float(np.max(np.abs(block))))
                    clipped += int(np.count_nonzero(np.abs(block) >= .999))
                    output.write(block)
                    remaining -= len(block)
            copy_frames(q)
            silence = np.zeros(65536, dtype=np.float32)
            remaining = pause_frames
            while remaining:
                checkpoint()
                frames = min(remaining, len(silence))
                output.write(silence[:frames])
                remaining -= frames
            original.seek(duration - a)
            copy_frames(a)
        checkpoint()
        if count != q + a or clipped or power / max(1, count) < 1e-14:
            raise ValueError("来源语音为空、削波或时长异常。")
        frames = q + a + pause_frames
        result = {key: value for key, value in record.items() if key not in {
            "_qa_source_pause_seconds", "response_wait_frames", "render_signature", "speech_track_path",
            "speech_audio_sha256", "speech_signal"}}
        result.update(id=item.id, topic=item.topic, part=item.part, track_path=str(target), segments=segments,
                      duration_frames=frames, qa_pause_frames=pause_frames,
                      qa_pause_recomposed_from_audio_sha256=record["audio_sha256"],
                      qa_recomposition_seconds=time.perf_counter() - started,
                      input_signature=synthesis_signature(item, actual), audio_sha256=file_sha(temporary),
                      signal={"frames": frames, "sample_rate": RATE, "channels": 1,
                              "duration_seconds": frames / RATE, "finite": True, "peak": peak,
                              "rms_dbfs": 10 * math.log10(max(power / frames, 1e-24)),
                              "effectively_silent": False, "clipping_frames": 0})
        checkpoint()
        # Publish a complete WAV and then the authoritative JSON. A cancellation
        # after this point leaves a valid reusable cache, never a partial record.
        atomic_replace(temporary, target)
        committed_audio = True
        atomic_json(target_record, result)
        published = True
        return result
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        if committed_audio and not published and not target_existed:
            try:
                io_path(target).unlink(missing_ok=True)
            except OSError:
                pass


def render_signature(record: dict, response_wait_frames: int | None = None) -> str:
    """A derived presentation depends on item identity, speech bytes, and effective wait."""
    frames = record.get("response_wait_frames", 0) if response_wait_frames is None else response_wait_frames
    return content_sha({"id": record.get("id"), "input_signature": record.get("input_signature"),
                        "speech_audio_sha256": record.get("speech_audio_sha256") or record.get("audio_sha256"),
                        "response_wait_frames": frames, "pipeline": RENDER_VERSION})


def _legacy_render_signature(record: dict, response_wait_frames: int | None = None) -> str:
    """Recognize older topic/part-bound signatures if ever encountered."""
    frames = record.get("response_wait_frames", 0) if response_wait_frames is None else response_wait_frames
    return content_sha({"id": record.get("id"), "topic": record.get("topic"), "part": record.get("part"),
                        "input_signature": record.get("input_signature"),
                        "speech_audio_sha256": record.get("speech_audio_sha256") or record.get("audio_sha256"),
                        "response_wait_frames": frames, "pipeline": RENDER_VERSION})


def render_signature_matches(record: dict) -> bool:
    return record.get("render_signature") in {render_signature(record), _legacy_render_signature(record)}


def record_matches(record: dict, item, settings, expected_model: str | None = None, *,
                   spoken_text_version=SPOKEN_TEXT_VERSION) -> bool:
    """A playable record must match both speech and the requested response wait."""
    if not speech_record_matches(record, item, settings, expected_model,
                                 spoken_text_version=spoken_text_version):
        return False
    frames = record.get("response_wait_frames", 0)
    expected = unanswered_wait_seconds(item, settings) * RATE
    if type(frames) is not int or frames != expected:
        return False
    if frames and (record.get("mode") != "questions" or record.get("answer_frames") != 0
                   or type(record.get("question_frames")) is not int
                   or record["question_frames"] <= 0
                   or record.get("duration_frames") != record["question_frames"] + frames):
        return False
    # Old records have no render fields and represented precisely zero extra wait.
    if "render_signature" not in record:
        return frames == 0
    return (render_signature_matches(record)
            and (not frames or bool(record.get("speech_audio_sha256"))))


def compose_response_wait(record: dict, item, settings, work_dir: Path | None = None, cancel=None) -> dict:
    """Append bounded, streamed silence without rewriting or normalizing speech.

    work_dir is the original TTS cache directory. Its track.wav/record.json stay
    untouched; derived WAVs are siblings at cache/r-<render_signature>/ to avoid
    nesting two full hash components under Windows' traditional path limit.
    """
    import math
    import numpy as np
    import soundfile as sf
    from .paths import atomic_json

    def checkpoint():
        if cancel is not None and cancel.is_set():
            raise Cancelled()

    checkpoint()
    if not speech_record_matches(record, item, settings):
        raise ValueError("语音缓存与当前题目不一致。")
    original_wait = record.get("response_wait_frames", 0)
    if type(original_wait) is not int or not 0 <= original_wait <= RATE * 600:
        raise ValueError("等待时长记录无效。")
    source = Path(record.get("speech_track_path") or record["track_path"])
    source_sha = record.get("speech_audio_sha256") or record.get("audio_sha256")
    if not source_sha or file_sha(_io_path(source)) != source_sha:
        raise ValueError("来源语音缓存已变化，请重新生成。")
    frames = unanswered_wait_seconds(item, settings) * RATE
    speech_frames = record["duration_frames"] - original_wait
    info = sf.info(str(_io_path(source)))
    if info.samplerate != RATE or info.channels != 1 or info.frames != speech_frames:
        raise ValueError("来源语音缓存时长或格式无效。")
    base = {**record, "id": item.id, "topic": item.topic, "part": item.part,
            "speech_track_path": str(source), "speech_audio_sha256": source_sha,
            "speech_signal": record.get("speech_signal") or record.get("signal"),
            "response_wait_frames": frames, "duration_frames": speech_frames + frames}
    signature = render_signature(base, frames)
    base["render_signature"] = signature
    if not frames:
        # At zero, the original WAV is the final product; do not create a copy.
        return {**base, "track_path": str(source), "audio_sha256": source_sha,
                "signal": base["speech_signal"]}
    if base.get("mode", "qa") != "questions" or base.get("answer_frames") != 0:
        raise ValueError("只有无答案题目可以追加等待。")
    if speech_frames != base.get("question_frames"):
        raise ValueError("来源问题音频包含多余内容。")
    speech_directory = Path(work_dir) if work_dir is not None else source.parent
    directory = speech_directory.parent / ("r-" + signature)
    audio_path = directory / "track.wav"
    record_path = directory / "record.json"
    legacy_directory = speech_directory / "renders" / _legacy_render_signature(base, frames)
    legacy_cache = None
    for candidate in (directory, legacy_directory):
        candidate_record, candidate_audio = candidate / "record.json", candidate / "track.wav"
        if not _io_path(candidate_record).is_file() or not _io_path(candidate_audio).is_file():
            continue
        try:
            old = read_json(_io_path(candidate_record))
            if (record_matches(old, item, settings) and old.get("speech_audio_sha256") == source_sha
                    and old.get("duration_frames") == speech_frames + frames
                    and old.get("audio_sha256") == file_sha(_io_path(candidate_audio))):
                restored = {**old, "id": item.id, "topic": item.topic, "part": item.part, "render_signature": signature,
                            "track_path": str(audio_path), "speech_track_path": str(source)}
                if candidate == directory:
                    return restored
                legacy_cache = (restored, candidate_audio)
                break
        except (OSError, ValueError, KeyError):
            pass
    _io_path(directory).mkdir(parents=True, exist_ok=True)
    temporary = _io_path(audio_path.with_name("t" + uuid.uuid4().hex[:8] + ".tmp"))
    if legacy_cache:
        # Preserve a valid old cache and its mtime, while publishing a shorter
        # path usable by the existing player/export pipeline as well.
        restored, legacy_audio = legacy_cache
        try:
            with _io_path(legacy_audio).open("rb") as cached, temporary.open("wb") as target:
                for block in iter(lambda: cached.read(65536), b""):
                    checkpoint()
                    target.write(block)
            checkpoint()
            atomic_replace(temporary, audio_path)
            atomic_json(record_path, restored)
            return restored
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    count = clipped = 0
    power = peak = 0.0
    try:
        with sf.SoundFile(str(io_path(source)), mode="r") as speech, sf.SoundFile(
                str(temporary), mode="w", samplerate=RATE, channels=1, subtype="FLOAT", format="WAV") as target:
            for block in speech.blocks(blocksize=65536, dtype="float32", always_2d=False):
                checkpoint()
                if not np.isfinite(block).all():
                    raise ValueError("来源语音包含无效采样。")
                count += len(block)
                power += float(np.sum(block.astype(np.float64) ** 2))
                peak = max(peak, float(np.max(np.abs(block))))
                clipped += int(np.count_nonzero(np.abs(block) >= .999))
                target.write(block)
            silence = np.zeros(65536, dtype=np.float32)
            remaining = frames
            while remaining:
                checkpoint()
                block_frames = min(remaining, len(silence))
                target.write(silence[:block_frames])
                remaining -= block_frames
        checkpoint()
        if count != speech_frames or clipped or power / max(1, count) < 1e-14:
            raise ValueError("来源语音为空、削波或时长异常。")
        atomic_replace(temporary, audio_path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    duration = speech_frames + frames
    base.update(track_path=str(audio_path), audio_sha256=file_sha(audio_path),
                signal={"frames": duration, "sample_rate": RATE, "channels": 1,
                        "duration_seconds": duration / RATE, "finite": True, "peak": peak,
                        "rms_dbfs": 10 * math.log10(max(power / duration, 1e-24)),
                        "effectively_silent": False, "clipping_frames": 0})
    atomic_json(record_path, base)
    return base


def sentence_chunks(text: str, max_words: int = 45, *, preserve_alternatives: bool = False) -> list[str]:
    """Preserve every source token; abbreviations/decimals do not end a sentence."""
    from .limits import count_words
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    pieces = []
    abbreviations = {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e"}
    for paragraph in text.split("\n"):
        paragraph = " ".join(paragraph.split())
        if not paragraph:
            continue
        start = 0
        boundaries = []
        for match in re.finditer(r'[.!?]["\u201d\u2019\'\)\]]*\s+', paragraph):
            prefix = paragraph[:match.start() + 1]
            token = prefix.split()[-1].strip('"\u201c\u201d\'([').rstrip(".").lower()
            if token in abbreviations or re.fullmatch(r"(?:[a-z]\.)+[a-z]", token):
                continue
            boundaries.append(match.end())
        for end in [*boundaries, len(paragraph)]:
            sentence = paragraph[start:end].strip()
            start = end
            words = sentence.split()
            while len(words) > max_words:
                # Prefer a clause boundary near the end of a safe inference window.
                split = max_words
                for index in range(max_words - 1, max_words // 2, -1):
                    if words[index - 1].endswith((",", ";", ":")):
                        split = index
                        break
                if preserve_alternatives and "/" in " ".join(words):
                    from .spoken_text import alternative_spans
                    remaining = " ".join(words)
                    positions = list(re.finditer(r"\S+", remaining))
                    boundary = positions[split].start()
                    for begin, finish in alternative_spans(remaining):
                        if begin < boundary < finish:
                            first_word = next(index for index, match in enumerate(positions)
                                              if match.start() <= begin < match.end())
                            after_words = next((index for index, match in enumerate(positions)
                                                if match.start() >= finish), len(words))
                            # Prefer moving the entire option group to the next
                            # inference. Tiny custom windows still make progress.
                            split = first_word if first_word else after_words
                            break
                pieces.append(" ".join(words[:split]))
                words = words[split:]
            if words:
                pieces.append(" ".join(words))
    # Merge punctuation-only chunks (e.g. spaced ellipses ". . ." or "---") into
    # an adjacent spoken chunk so Kokoro never receives unpronounceable tokens.
    merged: list[str] = []
    pending_punct: list[str] = []
    for piece in pieces:
        if count_words(piece) == 0:
            if merged:
                merged[-1] = merged[-1] + " " + piece
            else:
                pending_punct.append(piece)
        else:
            if pending_punct:
                piece = " ".join(pending_punct) + " " + piece
                pending_punct.clear()
            merged.append(piece)
    if pending_punct:
        if merged:
            merged[-1] = merged[-1] + " " + " ".join(pending_punct)
        else:
            merged.append(" ".join(pending_punct))
    pieces = merged
    if " ".join(" ".join(pieces).split()) != " ".join(text.split()):
        raise ValueError("分段未完整保留原文。")
    return pieces


def inference_chunks(text: str, *, spoken_text_version=SPOKEN_TEXT_VERSION) -> list[str]:
    """Preserve new option boundaries without rewriting legacy cache semantics."""
    if spoken_text_version not in SUPPORTED_SPOKEN_TEXT_VERSIONS:
        raise ValueError("不支持的朗读文本规则版本。")
    return sentence_chunks(text, preserve_alternatives=spoken_text_version != LEGACY_SPOKEN_TEXT_VERSION)


def ascii_espeak_data() -> tuple[str, str]:
    import espeakng_loader
    original = Path(espeakng_loader.get_data_path()).resolve()
    library = str(Path(espeakng_loader.get_library_path()).resolve())
    if str(original).isascii() or os.name != "nt":
        return str(original), library
    short = ctypes.create_unicode_buffer(32768)
    if ctypes.windll.kernel32.GetShortPathNameW(str(original), short, len(short)) and short.value.isascii():
        return short.value, library
    # Only public pronunciation data is copied here; never project text or audio.
    candidates = [Path(tempfile.gettempdir())]
    for name in ("PUBLIC", "PROGRAMDATA"):
        if os.environ.get(name):
            candidates.append(Path(os.environ[name]) / "SpeakingAudioMakerRuntime")
    required_files = ("phontab", "phonindex", "phondata", "intonations")
    expected_sha = file_sha(original / "phontab")
    signature = expected_sha[:16]
    def _valid(directory: Path) -> bool:
        return (directory.is_dir()
                and all((directory / name).is_file() for name in required_files)
                and file_sha(directory / "phontab") == expected_sha)
    for base in candidates:
        target = base / ("speaking-audio-espeak-" + signature) / "espeak-ng-data"
        if not str(target).isascii():
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if _valid(target):
                return str(target), library
            staging = target.with_name("tmp-" + uuid.uuid4().hex[:8])
            try:
                shutil.copytree(original, staging)
                if not _valid(staging):
                    continue
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
                try:
                    os.replace(staging, target)
                except OSError:
                    if _valid(target):
                        return str(target), library
                    raise
                return str(target), library
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
        except OSError:
            continue
    raise RuntimeError("语音字典需要可写的英文路径。请将软件解压到英文路径后再试。")


def speech_work(item, settings, *, spoken_text_version=SPOKEN_TEXT_VERSION) -> dict:
    """Count exactly the chunks sent to the model, without loading the model."""
    from .limits import make_prompt, count_words
    actual = effective_settings(item, settings)
    texts = [make_prompt(item)] + ([item.answer] if actual.mode == "qa" else [])
    chunks = [spoken_text(chunk, item.pronunciations, version=spoken_text_version)
              for text in texts for chunk in inference_chunks(text, spoken_text_version=spoken_text_version)]
    return {"characters": sum(map(len, chunks)), "words": sum(count_words(chunk) for chunk in chunks),
            "segments": len(chunks)}


def selected_model(root: Path | None = None) -> dict:
    models = (root or resource_root()) / "models"
    selection = read_json(models / "selected.json")
    model_path = models / selection["filename"]
    voices_path = models / selection.get("voices_filename", "voices-v1.0.bin")
    for path, key in ((model_path, "sha256"), (voices_path, "voices_sha256")):
        if not path.is_file():
            raise FileNotFoundError("模型文件缺失，请重新解压完整运行包。")
        if selection.get(key) and file_sha(path) != selection[key]:
            raise ValueError("模型校验失败，请重新解压完整运行包。")
    return {**selection, "model_path": str(model_path), "voices_path": str(voices_path), "models_dir": str(models)}


class SpeechEngine:
    def __init__(self, config: dict | None = None, execution: dict | None = None):
        started = time.perf_counter()
        self.config = config or selected_model()
        target = execution_profile(execution)
        self.segment_lifecycle = None
        import onnxruntime as ort
        from kokoro_onnx import Kokoro
        from kokoro_onnx.config import EspeakConfig
        # Prevent unrelated system-wide phonemizer env vars from hijacking the bundled eSpeak DLL.
        os.environ.pop("PHONEMIZER_ESPEAK_LIBRARY", None)
        os.environ.pop("PHONEMIZER_ESPEAK_DATA_PATH", None)
        data, library = ascii_espeak_data()
        vocab = None
        if self.config.get("vocab_filename"):
            vocab = str(Path(self.config["models_dir"]) / self.config["vocab_filename"])

        def _make_options(threads: int):
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = threads
            opts.inter_op_num_threads = 1
            opts.log_severity_level = 3
            try:
                opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
            except Exception:
                pass
            return opts

        def _build_kokoro(providers: list[str], threads: int):
            sess = ort.InferenceSession(self.config["model_path"], sess_options=_make_options(threads),
                                        providers=providers)
            mdl = Kokoro.from_session(sess, self.config["voices_path"],
                                      espeak_config=EspeakConfig(lib_path=library, data_path=data),
                                      vocab_config=vocab)
            return sess, mdl

        get_avail = getattr(ort, "get_available_providers", None)
        avail = list(get_avail()) if callable(get_avail) else []
        want_cuda = (target.get("provider") == "CUDAExecutionProvider"
                     and not target.get("force_cpu")
                     and "CUDAExecutionProvider" in avail)

        if want_cuda:
            try:
                self.session, self.model = _build_kokoro(
                    ["CUDAExecutionProvider", "CPUExecutionProvider"], target["threads"]
                )
                active_providers = (list(self.session.get_providers())
                                    if callable(getattr(self.session, "get_providers", None))
                                    else ["CUDAExecutionProvider"])
                if "CUDAExecutionProvider" not in active_providers:
                    raise RuntimeError("CUDAExecutionProvider 未在当前会话中激活")
                # Real short-sentence inference self-test before advertising GPU acceleration.
                self.create("Ready.", "af_heart", 1.0)
                self.execution_profile = {k: v for k, v in target.items() if k != "force_cpu"}
            except Exception as exc:
                _LOGGER.warning("CUDA GPU self-test failed, falling back to CPU (%s: %s)",
                                type(exc).__name__, exc)
                self.session = None
                self.model = None
                gc.collect()
                fallback = cpu_profile()
                fallback["fallback_from"] = target.get("device_name", "NVIDIA GPU")
                fallback["fallback_reason"] = f"{type(exc).__name__}: {exc}"[:160]
                self.execution_profile = fallback
                self.session, self.model = _build_kokoro(["CPUExecutionProvider"], fallback["threads"])
        else:
            self.execution_profile = cpu_profile()
            self.session, self.model = _build_kokoro(["CPUExecutionProvider"], self.execution_profile["threads"])
        self.load_seconds = time.perf_counter() - started
        self.signature = model_signature(self.config)

    def create(self, text: str, voice: str, speed: float):
        import numpy as np
        if voice not in {"af_heart", "am_michael"}:
            raise ValueError("不支持的声线。")
        if speed not in (0.9, 1.0, 1.1):
            raise ValueError("不支持的语速。")
        result, sample_rate = self.model.create(text, voice=voice, speed=speed, lang="en-us")
        result = np.asarray(result, dtype=np.float32).reshape(-1)
        if sample_rate != RATE or len(result) < RATE // 10 or not np.isfinite(result).all():
            raise ValueError("合成结果为空、异常或过短，请调整该句后重试。")
        if len(result) > RATE * max(60, len(text.split()) * 5):
            raise ValueError("合成时长异常，请调整该句后重试。")
        return result

    def synthesize_item(self, item, settings, work_dir: Path, cancel=None, progress=None) -> dict:
        import numpy as np
        from .audio import process_audio, write_wav, signal_stats
        from .limits import make_prompt, count_words
        from .paths import atomic_json

        settings = effective_settings(item, settings)
        io_path(work_dir).mkdir(parents=True, exist_ok=True)
        pieces, segments, offset = [], [], 0
        started = time.perf_counter()
        question_frames = answer_frames = 0
        parts = [("question", make_prompt(item), settings.question_voice)]
        if settings.mode == "qa":
            if not item.answer.strip():
                raise ValueError("问答录音需要填写所选题目的答案。")
            parts.append(("answer", item.answer, settings.answer_voice))
        for kind, original, voice in parts:
            samples, local_segments, local_offset = [], [], 0
            chunks = inference_chunks(original)
            if not chunks:
                raise ValueError("朗读内容为空。")
            for index, chunk in enumerate(chunks):
                if cancel and cancel.is_set():
                    raise Cancelled()
                if progress:
                    progress(kind, index + 1, len(chunks))
                spoken = spoken_text(chunk, item.pronunciations)
                lifecycle = getattr(self, "segment_lifecycle", None)
                segment_started = time.perf_counter()
                successful, audio_frames = False, 0
                if lifecycle:
                    lifecycle("segment_start", kind=kind, segment=index + 1, segments=len(chunks), stage="inference",
                              characters=len(spoken), words=count_words(spoken), voice=voice)
                try:
                    audio = self.create(spoken, voice, settings.speed)
                    audio_frames = len(audio)
                    successful = not (cancel and cancel.is_set())
                finally:
                    if lifecycle:
                        lifecycle("segment_end", kind=kind, segment=index + 1, segments=len(chunks), stage="inference",
                                  success=successful, elapsed_seconds=time.perf_counter() - segment_started,
                                  characters=len(spoken), words=count_words(spoken), frames=audio_frames, voice=voice)
                if cancel and cancel.is_set():
                    raise Cancelled()
                local_segments.append({"kind": kind, "text": chunk, "start_frame": local_offset,
                                       "end_frame": local_offset + len(audio)})
                samples.append(audio)
                local_offset += len(audio)
                if index < len(chunks) - 1:
                    pause = np.zeros(round(RATE * .16), dtype=np.float32)
                    samples.append(pause)
                    local_offset += len(pause)
            if getattr(self, "segment_lifecycle", None):
                self.segment_lifecycle("stage", stage="processing")
            processed, stats = process_audio(np.concatenate(samples))
            if len(processed) != local_offset:
                raise ValueError("音量处理改变了字幕时间轴。")
            for segment in local_segments:
                segments.append({**segment, "start_frame": segment["start_frame"] + offset,
                                 "end_frame": segment["end_frame"] + offset})
            pieces.append(processed)
            offset += len(processed)
            if kind == "question":
                question_frames = len(processed)
                if settings.mode == "qa":
                    silence = np.zeros(round(RATE * settings.pause_seconds), dtype=np.float32)
                    pieces.append(silence)
                    offset += len(silence)
            else:
                answer_frames = len(processed)
        joined = np.concatenate(pieces)
        if getattr(self, "segment_lifecycle", None):
            self.segment_lifecycle("stage", stage="processing")
        audio_path = work_dir / "track.wav"
        write_wav(audio_path, joined)
        record = {"id": item.id, "topic": item.topic, "part": item.part,
                  "mode": settings.mode, "question": item.question, "cues": item.cues,
                  "answer": item.answer if settings.mode == "qa" else "",
                  "voice_question": settings.question_voice,
                  "voice_answer": settings.answer_voice if settings.mode == "qa" else None,
                  "track_path": str(audio_path), "question_frames": question_frames,
                  "answer_frames": answer_frames, "duration_frames": len(joined), "segments": segments,
                  "generation_seconds": time.perf_counter() - started, "model_signature": self.signature,
                  "execution_profile": getattr(self, "execution_profile", execution_profile()),
                  "spoken_text_version": SPOKEN_TEXT_VERSION,
                  "input_signature": synthesis_signature(item, settings),
                  "audio_sha256": file_sha(audio_path), "signal": signal_stats(joined)}
        atomic_json(work_dir / "record.json", record)
        return compose_response_wait(record, item, settings, work_dir, cancel)


def worker_main(requests, responses, cancel_event, config: dict):
    """One resident model, one serial job; UI process never performs inference."""
    engine = None
    loaded_execution = None
    cuda_disabled = False
    while True:
        try:
            request = requests.get(timeout=IDLE_UNLOAD_SECONDS if engine is not None else None)
        except queue.Empty:
            # Release resident ~1 GB FP32 weights after idle period on user laptops.
            engine = None
            loaded_execution = None
            gc.collect()
            continue
        if request is None:
            return
        job_id = request["job_id"]
        attempt_id = request.get("attempt_id", 0)
        execution = None

        def emit(event, **values):
            responses.put({"event": event, "job_id": job_id, "attempt_id": attempt_id, **values})

        def _requested_execution():
            if cuda_disabled:
                return {**cpu_profile(), "force_cpu": True}
            return execution_profile(request.get("execution_profile"))

        def _load_engine(target_exec, *, use_explicit_exec: bool):
            nonlocal engine, loaded_execution, cuda_disabled
            engine = None
            gc.collect()
            engine = (SpeechEngine(config, execution=target_exec) if use_explicit_exec
                      else SpeechEngine(config))
            actual = getattr(engine, "execution_profile", target_exec)
            if actual.get("fallback_from"):
                cuda_disabled = True
            loaded_execution = actual
            return actual

        try:
            from .domain import QuestionItem, GenerationSettings
            from .limits import evaluate_limits
            if request.get("kind") == "pronunciation_preview":
                from .limits import count_words, inspect_body
                from .audio import process_audio, write_wav
                text = request["text"]
                if (not isinstance(text, str) or not text.strip() or len(text) > 200
                        or not 1 <= count_words(text) <= 20
                        or inspect_body(text, item_id="preview", line=1, label="试听")):
                    raise ValueError("短词试听内容无效。")
                if request.get("text_preprocessed") is not True:
                    text = spoken_text(text)
                if (len(text) > 200 or not 1 <= count_words(text) <= 20
                        or inspect_body(text, item_id="preview", line=1, label="试听")):
                    raise ValueError("调整后的短词试听须为 1–20 个词，且不超过 200 字符。")
                if cancel_event.is_set():
                    raise Cancelled()
                execution = _requested_execution()
                if engine is None or loaded_execution is None or (cuda_disabled and loaded_execution.get("provider") != "CPUExecutionProvider"):
                    emit("loading")
                    execution = _load_engine(execution, use_explicit_exec=("execution_profile" in request or cuda_disabled))
                else:
                    execution = loaded_execution
                engine.segment_lifecycle = None
                if cancel_event.is_set():
                    raise Cancelled()
                emit("preview_running")
                try:
                    audio = engine.create(text, request["voice"], request["speed"])
                except Exception as exc:
                    if execution.get("provider") == "CUDAExecutionProvider" and not cancel_event.is_set():
                        _LOGGER.warning("CUDA preview failed, falling back to CPU (%s)", type(exc).__name__)
                        cuda_disabled = True
                        execution = _load_engine({**cpu_profile(), "force_cpu": True}, use_explicit_exec=True)
                        execution["fallback_reason"] = f"{type(exc).__name__}: {exc}"[:160]
                        audio = engine.create(text, request["voice"], request["speed"])
                    else:
                        raise
                if cancel_event.is_set():
                    raise Cancelled()
                audio, _ = process_audio(audio)
                maximum = min(PREVIEW_CLIP_BYTES, request.get("max_audio_bytes", PREVIEW_CLIP_BYTES))
                if len(audio) * 4 + 256 > maximum:
                    raise ValueError("短词试听时长异常，已停止保存，请缩短读法后重试。")
                path = Path(request["path"])
                path.parent.mkdir(parents=True, exist_ok=True)
                write_wav(path, audio)
                if cancel_event.is_set():
                    path.unlink(missing_ok=True)
                    raise Cancelled()
                emit("preview_done")
                continue
            items = [QuestionItem.model_validate(x) for x in request["items"]]
            # All new work follows the actual answer content. Legacy mode values
            # are accepted only while validating already-published recordings.
            settings = GenerationSettings.model_validate(request["settings"]).model_copy(update={"mode": "auto"})
            report = evaluate_limits(items, request["edition"], mode=settings.mode)
            if not report.valid:
                raise ValueError("任务内容未通过版本额度或文本校验。")
            if cancel_event.is_set():
                raise Cancelled()
            execution = _requested_execution()
            # Production always supplies a validated model config. Keep the
            # signature-less mock worker contract for older integrations/tests.
            expected_model = (model_signature(config) if config.get("sha256") or config.get("model_path")
                              else getattr(engine, "signature", None))
            reused = generated = 0
            for index, item in enumerate(items):
                if cancel_event.is_set():
                    raise Cancelled()
                item_started = time.perf_counter()
                emit("stage", stage="cache", item_id=item.id)
                destination = Path(request["work_dirs"][item.id])
                forced = item.id in request.get("force_item_ids", []) if "force_item_ids" in request else request.get("force")
                cached = (None if forced else
                          read_speech_cache(destination, item, settings, expected_model,
                                            config=config if config.get("sha256") or config.get("model_path") else None))
                if cached:
                    emit("stage", stage="composing", item_id=item.id)
                    base = recompose_qa_pause(cached, item, settings, destination, cancel_event)
                    record = compose_response_wait(base, item, settings, destination, cancel_event)
                    reused += 1
                else:
                    if engine is None or loaded_execution is None or (cuda_disabled and loaded_execution.get("provider") != "CPUExecutionProvider"):
                        emit("loading", item_id=item.id, execution_profile=execution)
                        emit("segment_start", stage="load", item_id=item.id)
                        load_started = time.perf_counter()
                        loaded = False
                        try:
                            execution = _load_engine(execution, use_explicit_exec=("execution_profile" in request or cuda_disabled))
                            loaded = True
                        finally:
                            emit("segment_end", stage="load", item_id=item.id, success=loaded,
                                 elapsed_seconds=time.perf_counter() - load_started)
                        expected_model = engine.signature
                    else:
                        execution = loaded_execution
                    if cancel_event.is_set():
                        raise Cancelled()

                    def progress(kind, number, total):
                        emit("progress", item_id=item.id, done=index, total=len(items), kind=kind,
                             segment=number, segments=total)

                    def lifecycle(event, **values):
                        emit(event, item_id=item.id, **values)

                    engine.segment_lifecycle = lifecycle
                    try:
                        record = engine.synthesize_item(item, settings, destination, cancel_event, progress)
                    except Cancelled:
                        raise
                    except Exception as exc:
                        # Runtime GPU failure: preserve all prior items, fall back to CPU, and retry this item once.
                        if execution.get("provider") == "CUDAExecutionProvider" and not cancel_event.is_set():
                            _LOGGER.warning("CUDA inference failed on item %s, falling back to CPU (%s: %s)",
                                            item.id, type(exc).__name__, exc)
                            cuda_disabled = True
                            emit("loading", item_id=item.id, execution_profile=cpu_profile())
                            execution = _load_engine({**cpu_profile(), "force_cpu": True}, use_explicit_exec=True)
                            execution = {**execution, "fallback_from": "NVIDIA GPU",
                                         "fallback_reason": f"{type(exc).__name__}: {exc}"[:160]}
                            loaded_execution = execution
                            expected_model = engine.signature
                            engine.segment_lifecycle = lifecycle
                            record = engine.synthesize_item(item, settings, destination, cancel_event, progress)
                        else:
                            raise
                    generated += 1
                emit("record", record=record, done=index + 1, total=len(items), cached=cached is not None,
                     work_seconds=time.perf_counter() - item_started, execution_profile=execution)
            emit("done", execution_profile=execution, generated_count=generated, reused_count=reused)
        except Cancelled:
            emit("cancelled")
        except Exception as exc:
            # A cancel arriving during a failed inference still takes precedence
            # over device recovery and must never start an automatic CPU retry.
            if cancel_event.is_set():
                emit("cancelled")
            else:
                emit("failed", error=str(exc), error_type=type(exc).__name__,
                     execution_profile=execution)
                engine = None
                loaded_execution = None
                try:
                    import phonemizer.phonemize as _ph
                    if hasattr(_ph, "clear_backends_cache"):
                        _ph.clear_backends_cache()
                except Exception:
                    pass
            gc.collect()
