"""CPU audio processing and frame-accurate encoding, without Torch or subprocesses."""
from __future__ import annotations

from fractions import Fraction
import hashlib
import math
import os
from pathlib import Path
import uuid

import av
import numpy as np
import soundfile as sf

from .paths import atomic_replace, io_path

RATE = 24_000
BIT_RATE = 128_000


def _mono(audio) -> np.ndarray:
    result = np.asarray(audio, dtype=np.float32)
    if result.ndim != 1:
        raise ValueError("Audio must be a mono sample array")
    if not np.isfinite(result).all():
        raise ValueError("Audio contains non-finite samples")
    return np.ascontiguousarray(result)


def signal_stats(audio) -> dict:
    x = np.asarray(audio, dtype=np.float32).reshape(-1)
    finite = bool(np.isfinite(x).all())
    rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2))) if len(x) else 0.0
    return {"frames": len(x), "sample_rate": RATE, "channels": 1,
            "duration_seconds": len(x) / RATE, "finite": finite,
            "peak": float(np.max(np.abs(x))) if len(x) else 0.0,
            "rms_dbfs": 20 * math.log10(max(rms, 1e-12)),
            "effectively_silent": rms < 1e-7,
            "clipping_frames": int(np.count_nonzero(np.abs(x) >= .999))}


def iter_decoded_audio(path: Path):
    """Yield bounded float32 mono chunks at RATE, retaining the resampler tail."""
    with av.open(str(io_path(Path(path))), "r") as container:
        if not container.streams.audio:
            raise ValueError("The file has no audio stream")
        resampler = av.AudioResampler(format="fltp", layout="mono", rate=RATE)
        for frame in container.decode(container.streams.audio[0]):
            for converted in resampler.resample(frame):
                yield _mono(converted.to_ndarray().reshape(-1))
        for converted in resampler.resample(None):
            yield _mono(converted.to_ndarray().reshape(-1))


def decode_audio(path: Path) -> np.ndarray:
    chunks = list(iter_decoded_audio(Path(path)))
    if not chunks:
        raise ValueError("The file contains no audio samples")
    return np.concatenate(chunks).astype(np.float32, copy=False)


def read_wav(path: Path) -> np.ndarray:
    audio, rate = sf.read(str(io_path(Path(path))), dtype="float32", always_2d=True)
    if rate != RATE:
        return decode_audio(path)
    return _mono(audio.mean(axis=1))


def write_wav(path: Path, audio) -> None:
    path = Path(path)
    x = _mono(audio)
    if not len(x):
        raise ValueError("Cannot write empty audio")
    io_path(path.parent).mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("t" + uuid.uuid4().hex[:8] + ".tmp")
    try:
        sf.write(str(io_path(temporary)), x, RATE, subtype="FLOAT", format="WAV")
        atomic_replace(temporary, path)
    finally:
        try:
            io_path(temporary).unlink(missing_ok=True)
        except OSError:
            pass


def process_audio(audio) -> tuple[np.ndarray, dict]:
    """Bounded -22 dBFS normalization, then enhanced +6 dB/.89 peak limiter.

    The limiter is latency compensated. No samples are trimmed, rate changed,
    or silence inserted, so synthesis segment offsets remain valid.
    """
    x = _mono(audio)
    before = signal_stats(x)
    if not len(x) or before["effectively_silent"]:
        raise ValueError("Cannot process empty or effectively silent audio")
    gain = 10 ** ((-22.0 - before["rms_dbfs"]) / 20)
    gain = max(10 ** (-6 / 20), min(10 ** (6 / 20), gain))
    gain = min(gain, .92 / before["peak"])
    normalized = np.asarray(x * gain, dtype=np.float32)
    edge = min(round(RATE * .005), len(normalized) // 2)
    if edge:
        normalized[:edge] *= np.linspace(0, 1, edge, dtype=np.float32)
        normalized[-edge:] *= np.linspace(1, 0, edge, dtype=np.float32)

    graph = av.filter.Graph()
    source = graph.add_abuffer(sample_rate=RATE, format="fltp", layout="mono",
                               time_base=Fraction(1, RATE))
    volume = graph.add("volume", f"volume={10 ** (6 / 20)}:precision=float")
    limiter = graph.add("alimiter", "limit=0.89:attack=5:release=80:level=0:latency=1")
    sink = graph.add("abuffersink")
    source.link_to(volume)
    volume.link_to(limiter)
    limiter.link_to(sink)
    graph.configure()
    chunks = []

    def drain():
        while True:
            try:
                chunks.append(graph.pull().to_ndarray().reshape(-1))
            except (av.error.BlockingIOError, av.error.EOFError):
                return

    for pos in range(0, len(normalized), 4096):
        frame = av.AudioFrame.from_ndarray(
            np.ascontiguousarray(normalized[pos:pos + 4096][None, :]),
            format="fltp", layout="mono")
        frame.sample_rate, frame.time_base, frame.pts = RATE, Fraction(1, RATE), pos
        graph.push(frame)
        drain()
    graph.push(None)
    drain()
    result = _mono(np.concatenate(chunks))
    after = signal_stats(result)
    if len(result) != len(x):
        raise ValueError("Volume processing changed the sample count")
    if after["peak"] > .89001 or after["clipping_frames"]:
        raise ValueError("Volume processing exceeded the peak limit")
    return result, {"before": before, "after": after,
                    "normalization_gain_db": 20 * math.log10(gain),
                    "enhancement_gain_db": 6.0, "limiter_peak": .89,
                    "frames_preserved": True}


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with io_path(Path(path)).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def decoded_stats(path: Path, check_cancel=None, progress=None) -> dict:
    """Check a complete collection using bounded memory."""
    count = clipped = 0
    power = peak = 0.0
    for chunk in iter_decoded_audio(path):
        if check_cancel is not None:
            check_cancel()
        count += len(chunk)
        power += float(np.sum(chunk.astype(np.float64) ** 2))
        peak = max(peak, float(np.max(np.abs(chunk))) if len(chunk) else 0.)
        clipped += int(np.count_nonzero(np.abs(chunk) >= .999))
        if progress is not None:
            progress(count)
    return {"frames": count, "sample_rate": RATE, "channels": 1,
            "duration_seconds": count / RATE, "finite": True, "peak": peak,
            "rms_dbfs": 10 * math.log10(max(power / max(1, count), 1e-24)),
            "effectively_silent": power / max(1, count) < 1e-14,
            "clipping_frames": clipped}


def stream_mp3(path: Path, chunks, title: str = "AI 合成学习音频", *,
               subtitles: dict | None = None, artwork: dict | None = None,
               check_cancel=None, progress=None) -> dict:
    """Stream chunks and verify gapless MP3 decodes to exactly the input frames."""
    path = Path(path)
    io_path(path.parent).mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("t" + uuid.uuid4().hex[:8] + ".tmp")
    frames = omitted = 0
    def checkpoint():
        if check_cancel is not None:
            check_cancel()
    try:
        checkpoint()
        formats = [fmt.name for fmt in av.codec.Codec("libmp3lame", "w").audio_formats]
        fmt = "fltp" if "fltp" in formats else formats[0]
        resampler = av.AudioResampler(format=fmt, layout="mono", rate=RATE)
        with av.open(str(io_path(temporary)), "w", format="mp3") as container:
            container.metadata.update({"title": str(title), "artist": "口语随身听制作器",
                                       "comment": "AI 合成学习音频 / AI-synthesized learning audio"})
            stream = container.add_stream("libmp3lame", rate=RATE)
            stream.layout, stream.bit_rate, stream.codec_context.format = "mono", BIT_RATE, fmt
            stream.codec_context.thread_count = 1

            def mux(packet):
                nonlocal omitted
                # LAME occasionally emits an empty padding packet that hides the
                # preceding packet's discard-padding metadata in the MP3 muxer.
                if packet.duration == 0:
                    omitted += 1
                else:
                    container.mux(packet)

            for chunk in chunks:
                checkpoint()
                x = _mono(chunk)
                for pos in range(0, len(x), 4096):
                    checkpoint()
                    frame = av.AudioFrame.from_ndarray(
                        np.ascontiguousarray(x[pos:pos + 4096][None, :]), format="fltp", layout="mono")
                    frame.sample_rate, frame.time_base, frame.pts = RATE, Fraction(1, RATE), frames
                    frames += frame.samples
                    for converted in resampler.resample(frame):
                        for packet in stream.encode(converted):
                            mux(packet)
                    if progress is not None:
                        progress("encode", frames)
            if not frames:
                raise ValueError("Cannot encode empty audio")
            for converted in resampler.resample(None):
                for packet in stream.encode(converted):
                    mux(packet)
            for packet in stream.encode(None):
                mux(packet)
        embedded = None
        if subtitles is not None:
            from .subtitles import embed_subtitles
            embedded = embed_subtitles(temporary, subtitles, frames, checkpoint, artwork=artwork)
        stats = decoded_stats(temporary, check_cancel=checkpoint,
                              progress=(lambda count: progress("verify", count)) if progress else None)
        if stats["frames"] != frames:
            raise ValueError("Encoded audio does not preserve the sample count")
        if stats["effectively_silent"] or stats["clipping_frames"]:
            raise ValueError("Encoded audio is silent or clipped")
        checkpoint()
        atomic_replace(temporary, path)
        result = {**stats, "sha256": _digest(path), "bytes": io_path(path).stat().st_size,
                  "omitted_padding_packets": omitted}
        if embedded is not None:
            if "artwork" in embedded:
                result["embedded_artwork"] = embedded.pop("artwork")
            result["embedded_subtitles"] = embedded
        return result
    finally:
        try:
            io_path(temporary).unlink(missing_ok=True)
        except OSError:
            pass


def write_mp3(path: Path, audio, title: str = "AI 合成学习音频", *,
              subtitles: dict | None = None, check_cancel=None) -> dict:
    return stream_mp3(path, [_mono(audio)], title=title, subtitles=subtitles, check_cancel=check_cancel)
