"""CPU configuration and estimates learned only from real, successful work.

The on-disk history contains numeric aggregates and a machine/model fingerprint,
never questions, answers, filenames, audio, or separately generated benchmarks.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
import importlib.metadata
import math
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time

from .paths import atomic_json, content_sha, read_json

PHASES = ("export_validate", "export_tracks", "export_segments", "export_full", "zip")
TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
_NVIDIA_NAME_CACHE: tuple[bool, str | None] = (False, None)


def cpu_profile() -> dict:
    physical = None
    try:
        import psutil
        physical = psutil.cpu_count(logical=False)
    except (ImportError, OSError, RuntimeError):
        pass
    if type(physical) is int and physical > 0:
        # Leave 1 physical core of headroom on 4+ core laptops so the desktop UI stays smooth.
        threads = min(8, physical - 1) if physical >= 4 else physical
    else:
        logical = os.cpu_count()
        if type(logical) is int and logical >= 4:
            threads = min(4, logical // 2)
        else:
            threads = max(1, logical or 1)
    return {"provider": "CPUExecutionProvider", "device_id": 0, "device_name": "CPU", "threads": max(1, threads)}


def detect_nvidia_gpu_name() -> str | None:
    """Best-effort query of the first NVIDIA GPU name without importing CUDA."""
    global _NVIDIA_NAME_CACHE
    if _NVIDIA_NAME_CACHE[0]:
        return _NVIDIA_NAME_CACHE[1]
    name = None
    tool = shutil.which("nvidia-smi")
    if tool:
        try:
            res = subprocess.run(
                [tool, "--query-gpu=name", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=2.0, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0:
                first = next((line.strip() for line in res.stdout.splitlines() if line.strip()), "")
                if first:
                    name = first[:80]
        except (OSError, subprocess.SubprocessError):
            pass
    _NVIDIA_NAME_CACHE = (True, name)
    return name


def detect_execution_profile(*, allow_gpu: bool = True) -> dict:
    """Prefer NVIDIA CUDA when onnxruntime-gpu exposes it; never enable DirectML.

    DirectML fails on Kokoro FP32's dynamic 1D ConvTranspose (0x80070057) on
    tested Windows GPUs, so only CUDAExecutionProvider is eligible for automatic
    GPU acceleration (with mandatory startup self-test and CPU fallback).
    """
    base = cpu_profile()
    if not allow_gpu:
        return base
    try:
        import onnxruntime as ort
        get_providers = getattr(ort, "get_available_providers", None)
        providers = list(get_providers()) if callable(get_providers) else []
    except Exception:
        providers = []
    if "CUDAExecutionProvider" in providers:
        return {**base, "provider": "CUDAExecutionProvider",
                "device_name": detect_nvidia_gpu_name() or "NVIDIA GPU (CUDA)"}
    return base


def history_key(config: dict | None, profile: dict) -> str:
    runtime = "unknown"
    for package in ("onnxruntime", "onnxruntime-directml"):
        try:
            runtime = package + ":" + importlib.metadata.version(package)
            break
        except importlib.metadata.PackageNotFoundError:
            continue
    cpu = os.environ.get("PROCESSOR_IDENTIFIER", "")
    machine = os.environ.get("COMPUTERNAME", "")
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                cpu = str(winreg.QueryValueEx(key, "ProcessorNameString")[0]) + "|" + cpu
        except OSError:
            pass
    return content_sha({"schema": 1, "machine": machine, "cpu": cpu, "logical": os.cpu_count(),
                        "threads": profile["threads"], "model": (config or {}).get("sha256"),
                        "voices": (config or {}).get("voices_sha256"), "runtime": runtime})


def _positive(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


class TimingHistory:
    def __init__(self, path: Path, key: str):
        self.path, self.key = path, key
        self._lock = threading.RLock()
        self.values = {}
        try:
            raw = read_json(path)
            if raw.get("key") == key:
                for stage, value in raw.get("aggregates", {}).items():
                    if stage not in {"speech", *PHASES} or not isinstance(value, dict):
                        continue
                    if all(_positive(value.get(k)) for k in ("units", "seconds", "samples")):
                        self.values[stage] = {k: float(value[k]) for k in ("units", "seconds", "samples")}
                        if stage == "speech" and _positive(value.get("frames")):
                            self.values[stage]["frames"] = float(value["frames"])
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def add(self, stage, units, seconds, frames=0):
        if stage not in {"speech", *PHASES} or not _positive(units) or not _positive(seconds):
            return
        with self._lock:
            row = self.values.setdefault(stage, {"units": 0., "seconds": 0., "samples": 0.})
            # A bounded aggregate adapts as the user's machine workload changes.
            if row["samples"] >= 100:
                for field in ("units", "seconds", "samples"):
                    row[field] *= .9
                if stage == "speech" and _positive(frames) and "frames" in row:
                    row["frames"] *= .9
            row["units"] += units
            row["seconds"] += seconds
            row["samples"] += 1
            if stage == "speech" and _positive(frames):
                row["frames"] = row.get("frames", 0.) + frames

    def save(self):
        try:
            with self._lock:
                snapshot = {stage: dict(value) for stage, value in list(self.values.items())}
            atomic_json(self.path, {"schema": 1, "key": self.key, "aggregates": snapshot})
        except OSError:
            # Optional timing history must never fail a valid recording/export.
            pass


class JobEstimate:
    def __init__(self, work: dict[str, dict], history: TimingHistory, *, export_characters=0,
                 export_silence_frames=0, export_options=None, clock=time.monotonic):
        self.clock, self.started = clock, clock()
        self.history = history
        self.remaining = {key: row["characters"] for key, row in work.items()}
        self.recent = deque(maxlen=24)
        self.successes = 0
        self.phase = "queued"
        self.status = "running"
        self.current = None
        self.phase_progress = None
        self.phase_started = None
        self.phase_totals = {}
        self.completed_phases = set()
        self.export_characters = export_characters
        self.export_silence_frames = export_silence_frames
        from .domain import ExportOptions
        self.export_options = ExportOptions.legacy() if export_options is None else ExportOptions.model_validate(export_options)
        self.finished_elapsed = None
        self._reused_export_phases = set()

    def stage(self, phase):
        self.phase = phase
        self.current = None
        self.phase_progress = None
        self.phase_started = None

    def segment_start(self, item_id, characters):
        self.phase = "speech"
        self.current = (item_id, characters, self.clock())

    def segment_end(self, item_id, success, characters=0, elapsed_seconds=0, frames=0, **unused):
        self.current = None
        if not success or not _positive(characters) or not _positive(elapsed_seconds) or not _positive(frames):
            return
        self.successes += 1
        self.recent.append((characters, elapsed_seconds, frames))
        self.remaining[item_id] = max(0, self.remaining.get(item_id, 0) - characters)
        self.history.add("speech", characters, elapsed_seconds, frames)

    def item_complete(self, item_id):
        self.remaining[item_id] = 0
        self.current = None

    def export_begin(self, total_frames, full_frames, estimated_zip_bytes, segment_frames=0):
        self.phase_totals = {"export_validate": total_frames, "export_tracks": 2 * total_frames,
                             "export_segments": 2 * segment_frames, "export_full": 2 * full_frames,
                             "zip": estimated_zip_bytes}
        self.stage("export_validate")

    def export_progress(self, stage, done, total, unit="frames", cache_reused=False, **unused):
        if stage not in PHASES or not isinstance(total, (int, float)) or total <= 0:
            return
        if self.phase != stage or self.phase_started is None:
            self.phase = stage
            self.phase_started = self.clock()
        self.phase_totals[stage] = total
        if cache_reused:
            self._reused_export_phases.add(stage)
        self.phase_progress = {"done": max(0, min(done, total)), "total": total, "unit": unit}
        if done >= total and stage not in self.completed_phases:
            self.completed_phases.add(stage)
            if stage not in self._reused_export_phases:
                self.history.add(stage, total, max(.000001, self.clock() - self.phase_started))
            self.phase_started = None

    def stop(self, status):
        self.status = status
        self.current = None
        self.finished_elapsed = max(0, self.clock() - self.started)
        self.history.save()

    def _speech_rate(self):
        old = self.history.values.get("speech", {})
        if self.successes < 3 and old.get("samples", 0) < 3:
            return None
        if len(self.recent) >= 3:
            return sum(row[1] for row in self.recent) / sum(row[0] for row in self.recent)
        return old.get("seconds", 0) / old["units"] if old.get("units", 0) else None

    def _export_remaining(self, predicted=False):
        totals = self.phase_totals
        if predicted:
            speech = self.history.values.get("speech", {})
            if not speech.get("frames") or not speech.get("units"):
                return None
            frames = self.export_characters * speech["frames"] / speech["units"] + self.export_silence_frames
            totals = {"export_validate": frames, "export_tracks": 2 * frames,
                      "export_segments": 2 * frames if self.export_options.include_segments else 0,
                      "export_full": 2 * frames if self.export_options.include_full else 0,
                      "zip": frames / 24000 * 16000 * (1 + int(self.export_options.include_full) + int(self.export_options.include_segments))}
        remaining = 0.
        for stage in PHASES:
            if stage in self.completed_phases:
                continue
            row = self.history.values.get(stage, {})
            units = totals.get(stage, 0)
            if not units:
                continue
            rate = row.get("seconds", 0) / row["units"] if row.get("units") else None
            if stage == self.phase and self.phase_progress and self.phase_started is not None:
                done = self.phase_progress["done"]
                if done > 0:
                    rate = max(.000001, self.clock() - self.phase_started) / done
                units = max(0, units - done)
            if rate is None or not _positive(totals.get(stage)):
                return None
            remaining += units * rate
        return remaining

    def snapshot(self):
        elapsed = self.finished_elapsed if self.finished_elapsed is not None else max(0, self.clock() - self.started)
        value = {"phase": self.phase, "status": "estimating", "scope": None,
                 "elapsed_seconds": round(elapsed, 1), "remaining_seconds": None,
                 "estimated_finish_at": None, "samples": self.successes,
                 "phase_progress": self.phase_progress, "includes_export": False}
        if self.status in TERMINAL or self.status == "cancelling":
            value["status"] = self.status
            if self.status == "completed":
                value.update(remaining_seconds=0, scope="total", includes_export=True)
            return value
        seconds = None
        if self.phase in {"speech", "processing", "cache", "composing"}:
            rate = self._speech_rate()
            remaining_chars = sum(self.remaining.values())
            if rate is not None and remaining_chars > 0:
                seconds = remaining_chars * rate
                if self.current:
                    seconds -= min(self.current[1] * rate, self.clock() - self.current[2])
                seconds = max(1., seconds)
                value["scope"] = "speech"
                additional = self._export_remaining(predicted=True)
                if additional is not None:
                    seconds += additional
                    value.update(scope="total", includes_export=True)
            elif remaining_chars == 0:
                additional = self._export_remaining(predicted=True)
                if additional is not None:
                    seconds = max(1., additional)
                    value.update(scope="total", includes_export=True)
        elif self.phase in PHASES:
            seconds = self._export_remaining()
            if seconds is not None:
                value.update(scope="total", includes_export=True)
            elif self.phase_progress and self.phase_progress["done"] > 0 and self.phase_started is not None:
                done, total = self.phase_progress["done"], self.phase_progress["total"]
                seconds = (total - done) * max(.000001, self.clock() - self.phase_started) / done
                value["scope"] = "phase"
        if seconds is not None:
            seconds = max(1, math.ceil(seconds * 1.1))
            value.update(status="estimated", remaining_seconds=seconds,
                         estimated_finish_at=(datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat())
        return value
