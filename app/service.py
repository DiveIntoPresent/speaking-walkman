from __future__ import annotations

import logging
import multiprocessing as mp
import math
import os
import pickle
import queue
import re
import shutil
import threading
import time
import uuid
import zipfile
from pathlib import Path

from .domain import ExportOptions, GenerationSettings, QuestionItem, effective_settings, unanswered_wait_seconds, project_export_options
from .engine import Cancelled, worker_main, cache_key, model_signature, record_matches, synthesis_signature, audio_settings, speech_work, RATE, PREVIEW_CLIP_BYTES
from .estimation import JobEstimate, TimingHistory, cpu_profile, detect_execution_profile, history_key
from .limits import evaluate_limits, validate_project_items, make_prompt, normalize_text, count_words, inspect_body
from .store import InvalidContent, now
from .paths import clear_readonly, content_sha, io_path, read_json, remove_file_retry, rmdir_retry, safe_child
from .spoken_text import spoken_text, SPOKEN_TEXT_VERSION, LEGACY_SPOKEN_TEXT_VERSION

ACTIVE = {"queued", "loading", "running", "cancelling", "exporting"}
SEGMENT_TIMEOUT_SECONDS = 180
PREVIEW_TIMEOUT_SECONDS = 30
PREVIEW_EXPIRY_SECONDS = 600
PREVIEW_CACHE_BYTES = 20 * 1_048_576
COVER_ART_BYTES = 25_090


def _remove_tree_best_effort(path: Path) -> None:
    target = io_path(path)
    if not target.exists():
        return
    for current, dirs, files in os.walk(target, topdown=False, followlinks=False):
        for name in files:
            try:
                p = Path(current) / name
                clear_readonly(p)
                remove_file_retry(p, timeout=0.6)
            except OSError:
                pass
        for name in dirs:
            try:
                p = Path(current) / name
                clear_readonly(p)
                rmdir_retry(p, timeout=0.6)
            except OSError:
                pass
    try:
        clear_readonly(target)
        rmdir_retry(target, timeout=0.6)
    except OSError:
        pass


def estimate_disk_space(items: list[QuestionItem], settings: GenerationSettings, export_options=None, *,
                        speech_items: list[QuestionItem] | None = None) -> dict:
    """Conservatively reserve speech, derived FLOAT WAVs, MP3s and their ZIP.

    When speech_items is provided, speech PCM bytes are reserved only for items
    that still need synthesis (cache misses) rather than already-cached items.
    """
    options = ExportOptions.legacy() if export_options is None else ExportOptions.model_validate(export_options)
    speech_item_ids = {item.id for item in speech_items} if speech_items is not None else None
    speech_seconds = uncached_speech_seconds = derived_seconds = wait_seconds = 0.0
    for item in items:
        actual = effective_settings(item, settings)
        characters = len(make_prompt(item, adjusted=True)) + (
            len(spoken_text(item.answer, item.pronunciations)) if actual.mode == "qa" else 0)
        # Eight characters/second is deliberately slower than typical English.
        seconds = max(1.0, characters / (8 * settings.speed))
        if actual.mode == "qa":
            seconds += settings.pause_seconds
        wait = unanswered_wait_seconds(item, settings)
        speech_seconds += seconds
        if speech_item_ids is None or item.id in speech_item_ids:
            uncached_speech_seconds += seconds
        wait_seconds += wait
        if wait:
            derived_seconds += seconds + wait
    gaps = sum(unanswered_wait_seconds(item, settings) == 0 for item in items[:-1])
    pcm_bytes_per_second = RATE * 4  # The WAV cache is mono float32.
    mp3_bytes_per_second = 128_000 // 8
    speech_pcm_bytes = math.ceil(uncached_speech_seconds * pcm_bytes_per_second)
    derived_pcm_bytes = math.ceil(derived_seconds * pcm_bytes_per_second)
    question_mp3_bytes = math.ceil((speech_seconds + wait_seconds) * mp3_bytes_per_second)
    layouts = int(options.include_full) + int(options.include_segments)
    compilation_mp3_bytes = layouts * math.ceil((speech_seconds + wait_seconds + gaps) * mp3_bytes_per_second)
    estimated_parts = max(1, math.ceil(len(items) / 8)) if options.include_segments else 0
    cover_bytes = COVER_ART_BYTES * (len(items) + estimated_parts + int(options.include_full))
    metadata_bytes = 1_048_576 + len(items) * 16_384 + cover_bytes
    zip_bytes = question_mp3_bytes + compilation_mp3_bytes + metadata_bytes
    # Keep one additional speech-sized allowance for chunks and processing.
    required = max(50_000_000, 2 * speech_pcm_bytes + derived_pcm_bytes + question_mp3_bytes
                   + compilation_mp3_bytes + zip_bytes + metadata_bytes)
    return {"required_bytes": required, "speech_pcm_bytes": speech_pcm_bytes,
            "temporary_speech_pcm_bytes": speech_pcm_bytes, "derived_pcm_bytes": derived_pcm_bytes,
            "individual_mp3_bytes": question_mp3_bytes, "compilation_mp3_bytes": compilation_mp3_bytes,
            "zip_bytes": zip_bytes, "metadata_bytes": metadata_bytes,
            "response_wait_seconds": int(wait_seconds), "compilation_gap_seconds": gaps}


class JobService:
    def __init__(self, store, config: dict | None, worker_target=worker_main, compute_manager=None):
        self.store, self.config = store, config
        # Auto-detect NVIDIA CUDA if onnxruntime-gpu exposes it; default to CPU otherwise.
        self.profile = detect_execution_profile()
        self.history = TimingHistory(store.root / "timing-history.json", history_key(config, self.profile))
        self.estimator = None
        self.worker_target = worker_target
        self.ctx = mp.get_context("spawn")
        self.requests, self.responses = self.ctx.Queue(), self.ctx.Queue()
        self.cancel_event = self.ctx.Event()
        self.worker = None
        self.active = None
        self.preview_active = None
        self.previews = {}
        self._preview_cleanup_pending = set()
        self.preview_root = store.root.parent / "pronunciation-previews"
        self._cleanup_previews(startup=True)
        self.exporting = None
        self._export_thread = None
        self.closed = False
        self._closing = False
        self._shutting_down = False
        self._request = None
        self._segment_started = None
        self._last_worker_activity = None
        self._worker_shutdown_failed = False
        self._live_export_progress = None
        self.lock = threading.RLock()
        self.maintenance_active = False
        from .project_deletion import ProjectDeletion
        self.deletions = ProjectDeletion(store, self.lock)
        self.deletions.resume()
        self.monitor = threading.Thread(target=self._monitor, daemon=True)
        self.monitor.start()

    def begin_shutdown(self):
        with self.lock:
            self._shutting_down = True
            self._worker_shutdown_failed = True

    def _ensure_worker(self):
        if self.worker is None or not self.worker.is_alive():
            self.worker = self.ctx.Process(target=self.worker_target,
                args=(self.requests, self.responses, self.cancel_event, self.config), daemon=True)
            self.worker.start()

    @property
    def is_busy(self):
        return bool(self.active or self.preview_active or self.deletions.active or self.maintenance_active)

    def compute_status(self):
        with self.lock:
            mode = "cuda" if self.profile.get("provider") == "CUDAExecutionProvider" else "cpu"
            return {"mode": mode, "status": "cleaning" if self.deletions.active else "previewing" if self.preview_active else "ready", "profile": dict(self.profile),
                    "job_active": self.is_busy}

    def _remove_preview_file(self, path):
        """Windows media readers may temporarily deny deletion; retry later."""
        path = Path(path)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            self._preview_cleanup_pending.add(path)
            return False
        self._preview_cleanup_pending.discard(path)
        return True

    def _preview_files(self):
        files = []
        for path in self.preview_root.iterdir():
            try:
                if (not path.is_symlink() and path.is_file()
                        and re.fullmatch(r"[a-f0-9]{32}\.wav(?:\.[a-f0-9]{32}\.tmp)?", path.name)):
                    files.append((path, path.stat()))
            except OSError:
                # A worker may atomically publish or cancel its temporary WAV
                # between directory listing and stat; retry on the next pass.
                continue
        return files

    def _cleanup_previews(self, startup=False, reserve_bytes=0):
        """Only delete files in our own bounded, temporary preview directory."""
        self.preview_root.mkdir(parents=True, exist_ok=True)
        if self.preview_root.is_symlink() or self.preview_root.is_junction():
            raise ValueError("临时试听目录无效。")
        for path in list(self._preview_cleanup_pending):
            self._remove_preview_file(path)
        current = time.time()
        for path, details in self._preview_files():
            if startup or current - details.st_mtime > PREVIEW_EXPIRY_SECONDS:
                self._remove_preview_file(path)
        if hasattr(self, "previews"):
            for key, value in list(self.previews.items()):
                if key != self.preview_active and current - value["created_at"] > PREVIEW_EXPIRY_SECONDS:
                    self._remove_preview_file(value["path"])
                    self.previews.pop(key, None)
        files = sorted(self._preview_files(), key=lambda row: row[1].st_mtime)
        total = sum(details.st_size for _, details in files)
        for path, details in files:
            if total + reserve_bytes <= PREVIEW_CACHE_BYTES:
                break
            if self._remove_preview_file(path):
                total -= details.st_size
        return total

    def _preview_public(self, preview):
        value = {key: preview[key] for key in ("id", "status", "client_revision", "message") if key in preview}
        if preview.get("error"):
            value["error"] = preview["error"]
        if preview["status"] == "completed" and Path(preview["path"]).is_file():
            value["audio_url"] = f'/api/projects/{preview["project_id"]}/pronunciation-previews/{preview["id"]}/audio'
        return value

    def start_pronunciation_preview(self, project_id, item_id, draft, source, replacement, variant,
                                    voice_role, settings, client_revision):
        with self.lock, self.store.lock:
            if self.closed or self._shutting_down:
                raise ValueError("软件正在退出，请重新打开后再试听。")
            if self.is_busy:
                raise ValueError("已有任务或试听正在运行，请完成或取消后重试。")
            if self._worker_shutdown_failed:
                raise ValueError("原合成进程未能退出，请重启软件后继续。")
            p = self.store.load(project_id)
            self._selection(self._project_items(p), [item_id])
            draft = QuestionItem.model_validate(draft)
            settings = GenerationSettings.model_validate(settings)
            if draft.id != item_id:
                raise ValueError("试听题目编号与当前题目不一致。")
            if variant not in {"original", "adjusted"} or voice_role not in {"question", "answer"}:
                raise ValueError("试听类型或声线角色无效。")
            source, replacement = normalize_text(source), normalize_text(replacement)
            for value in (source, replacement):
                if not value or len(value) > 200 or count_words(value) > 20 or not count_words(value):
                    raise ValueError("试听原文与读法均须为 1–20 个词，且不超过 200 字符。")
                if inspect_body(value, item_id=item_id, line=1, label="试听内容"):
                    raise ValueError("试听内容须为英文正文，不能包含中文、控制字符或维护标记。")
            body = "\n".join([draft.question, *draft.cues, draft.answer])
            folded_body = normalize_text(body).replace("\u2019", "'").replace("\u2018", "'")
            folded_source = source.replace("\u2019", "'").replace("\u2018", "'")
            if not re.search(r"(?<!\w)" + re.escape(folded_source) + r"(?!\w)", folded_body, re.IGNORECASE):
                raise ValueError("读音原文没有完整匹配当前题目的问题、提示点或答案。")
            # The original button reflects today's automatic reading. A user-
            # supplied replacement is already final and must not be expanded a
            # second time (for example when it deliberately contains a slash).
            prepared_text = spoken_text(source) if variant == "original" else replacement
            if (not prepared_text or len(prepared_text) > 200
                    or not 1 <= count_words(prepared_text) <= 20
                    or inspect_body(prepared_text, item_id=item_id, line=1, label="实际试听内容")):
                raise ValueError("实际试听读法须为 1–20 个词，且不超过 200 字符。")
            if not self.config:
                raise ValueError("本地模型尚未配置，请使用完整运行包。")
            # Reserve a strict upper bound before dispatch. Locked old WAVs
            # continue counting against the limit and can never be bypassed.
            if self._cleanup_previews(reserve_bytes=PREVIEW_CLIP_BYTES) + PREVIEW_CLIP_BYTES > PREVIEW_CACHE_BYTES:
                raise ValueError("临时试听文件仍被播放器占用，请停止播放或关闭其他试听后重试。")
            preview_id = uuid.uuid4().hex
            value = {"id": preview_id, "project_id": project_id, "client_revision": client_revision,
                     "status": "queued", "created_at": time.time(), "started": time.monotonic(),
                     "path": str(self.preview_root / (preview_id + ".wav")), "message": "等待本地试听"}
            self.previews[preview_id] = value
            self.preview_active = preview_id
            self.cancel_event.clear()
            request = {"kind": "pronunciation_preview", "job_id": preview_id,
                       "text": prepared_text, "text_preprocessed": True,
                       "spoken_text_version": SPOKEN_TEXT_VERSION,
                       "voice": settings.question_voice if voice_role == "question" else settings.answer_voice,
                       "speed": settings.speed, "path": value["path"], "execution_profile": dict(self.profile),
                       "max_audio_bytes": PREVIEW_CLIP_BYTES}
            try:
                self._dispatch(request)
            except Exception:
                self.cancel_event.set()
                self.preview_active = None
                self._segment_started = None
                self._last_worker_activity = None
                self.previews.pop(preview_id, None)
                try:
                    self._stop_worker()
                except Exception:
                    pass
                raise
            return self._preview_public(value)

    def get_pronunciation_preview(self, project_id, preview_id):
        with self.lock:
            self._cleanup_previews()
            value = self.previews.get(preview_id)
            if not value or value["project_id"] != project_id:
                raise KeyError("试听不存在或已过期。")
            return self._preview_public(value)

    def pronunciation_preview_audio(self, project_id, preview_id):
        with self.lock:
            value = self.get_pronunciation_preview(project_id, preview_id)
            if value["status"] != "completed" or "audio_url" not in value:
                raise KeyError("试听音频尚未完成或已过期。")
            path = Path(self.previews[preview_id]["path"])
            if path.is_symlink() or path.parent.resolve() != self.preview_root.resolve():
                raise KeyError("试听文件无效。")
            return path

    def cancel_pronunciation_preview(self, project_id, preview_id):
        with self.lock:
            self.get_pronunciation_preview(project_id, preview_id)
            value = self.previews[preview_id]
            value["delete_requested"] = True
            if self.preview_active == preview_id:
                self.cancel_event.set()
                value.update(status="cancelling", message="正在停止试听…")
            else:
                self._remove_preview_file(value["path"])
                value.update(status="cancelled", message="试听已关闭")
            return self._preview_public(value)

    def _finish_pronunciation_preview(self, status, error=None):
        if not self.preview_active:
            return
        value = self.previews[self.preview_active]
        if value.get("delete_requested") or self.cancel_event.is_set():
            status, error = "cancelled", None
        value.update(status=status, message={"completed": "试听已就绪", "failed": "试听失败，请重试",
                                            "cancelled": "试听已停止"}[status])
        if error:
            value["error"] = error
        if status != "completed":
            self._remove_preview_file(value["path"])
        self.preview_active = None
        self._segment_started = None
        self._cleanup_previews()

    def _preview_message(self, message):
        if not self.preview_active or message.get("job_id") != self.preview_active:
            return False
        value = self.previews[self.preview_active]
        event = message.get("event")
        if event in {"loading", "preview_running"} and not self.cancel_event.is_set():
            value.update(status="loading" if event == "loading" else "running",
                         message="正在加载语音模型…" if event == "loading" else "正在生成短词试听…")
        elif event == "preview_done":
            path = Path(value["path"])
            if not path.is_file() or path.stat().st_size <= 44 or path.stat().st_size > PREVIEW_CACHE_BYTES:
                self._finish_pronunciation_preview("failed", "试听音频为空或大小异常，请重试。")
            else:
                self._finish_pronunciation_preview("completed")
        elif event in {"failed", "cancelled"}:
            self._finish_pronunciation_preview(event, message.get("error"))
        return True

    def refresh_estimate(self, project):
        """Refresh response-only elapsed/ETA values through existing GET routes."""
        with self.lock:
            if self.active == (project.get("id"), (project.get("job") or {}).get("id")) and self.estimator:
                project["job"]["estimate"] = self.estimator.snapshot()
                if self._live_export_progress is not None:
                    project["job"]["export_progress"] = dict(self._live_export_progress)
            elif (project.get("job") or {}).get("status") in {"completed", "failed", "cancelled", "interrupted"}:
                job = project["job"]
                if job.get("estimate"):
                    job["estimate"].update(status=job["status"], estimated_finish_at=None,
                                           remaining_seconds=0 if job["status"] == "completed" else None)
            return project

    def _estimate(self, job, terminal=None):
        if self.estimator:
            if terminal:
                self.estimator.stop(terminal)
            job["estimate"] = self.estimator.snapshot()

    def _project_items(self, project):
        items = [QuestionItem.model_validate(item) for item in project["items"]]
        report = validate_project_items(items)
        if not report.valid:
            raise InvalidContent({"valid": False, "limits": report.model_dump(),
                                  "issues": [issue.model_dump() for issue in report.issues]})
        return items

    @staticmethod
    def _selection(items, ids):
        if (not isinstance(ids, list) or not ids or not all(isinstance(sid, str) for sid in ids)
                or len(ids) != len(set(ids)) or set(ids) - {item.id for item in items}):
            raise ValueError("所选题目编号无效，请至少选择一道题。")
        selected = set(ids)
        return [item for item in items if item.id in selected]

    def _limits(self, items, settings, *, spoken_text_version=SPOKEN_TEXT_VERSION):
        report = evaluate_limits(items, self.store.edition, mode=settings.mode,
                                 spoken_text_version=spoken_text_version)
        if not report.valid:
            raise InvalidContent({"valid": False, "limits": report.model_dump(),
                                  "issues": [issue.model_dump() for issue in report.issues]})

    def _records(self, records, items, settings, *, check_model=True,
                 spoken_text_version=SPOKEN_TEXT_VERSION):
        signature = model_signature(self.config) if self.config and check_model else None
        for item in items:
            record = records.get(item.id)
            if not isinstance(record, dict) or not record_matches(record, item, settings, signature,
                                                                 spoken_text_version=spoken_text_version):
                raise ValueError("所选录音与当前内容、声音或等待设置不一致，请重新生成相关题目。")

    def validate_audio_record(self, project: dict, item_id: str) -> dict:
        """Authorize one existing preview by its actual spoken text and mode."""
        items = self._selection(self._project_items(project), [item_id])
        settings = GenerationSettings.model_validate(project["settings"])
        record = project.get("records", {}).get(item_id, {})
        version = record.get("spoken_text_version", LEGACY_SPOKEN_TEXT_VERSION)
        self._limits(items, settings, spoken_text_version=version)
        self._records(project.get("records", {}), items, settings, check_model=False,
                      spoken_text_version=version)
        return project["records"][item_id]

    def validate_published_export(self, project: dict) -> dict:
        """Downloads must obey the current edition even for copied older projects."""
        exported = project.get("exports")
        if not isinstance(exported, dict):
            raise ValueError("当前项目还没有可下载的录音。")
        tracks = exported.get("tracks")
        if not isinstance(tracks, list) or not tracks or not all(isinstance(track, dict) for track in tracks):
            raise ValueError("导出目录缺少题目清单，请重新生成。")
        items = self._selection(self._project_items(project), [track.get("id") for track in tracks])
        settings = GenerationSettings.model_validate(project["settings"])
        if (exported.get("mode", "qa") != settings.mode
                or any(track.get("mode", "qa") != effective_settings(item, settings).mode
                       for track, item in zip(tracks, items))):
            raise ValueError("导出的录音模式与当前项目不一致，请重新生成。")
        if [item.id for item in items] != [track["id"] for track in tracks]:
            raise ValueError("导出题目顺序已变化，请重新生成。")
        if any(track.get("question") != item.question for track, item in zip(tracks, items)):
            raise ValueError("导出的问题与当前内容不一致，请重新生成。")
        version = exported.get("spoken_text_version", LEGACY_SPOKEN_TEXT_VERSION)
        self._limits(items, settings, spoken_text_version=version)
        # Published files remain playable after a model update. Their input and
        # mode must still match; only newly assembled jobs require today's model.
        self._records(project.get("records", {}), items, settings, check_model=False,
                      spoken_text_version=version)
        for track, item in zip(tracks, items):
            frames = track.get("response_wait_frames", 0)
            record = project["records"][item.id]
            if (type(frames) is not int or frames != unanswered_wait_seconds(item, settings) * RATE
                    or track.get("render_signature") != record.get("render_signature")):
                raise ValueError("导出的等待时长与当前项目不一致，请重新生成相关题目。")
        return exported

    def published_export(self, project, export_id=None):
        """Return only a completed publication authorized by today's edition.

        New manifests carry immutable inputs, so later edits do not make old
        downloads disappear or accidentally apply today's smaller quota text.
        Legacy files without those inputs still use the stricter current checks.
        """
        current = project.get("exports")
        current_id = current.get("export_id") if isinstance(current, dict) else None
        allowed = {value for value in (current_id, project.get("last_successful_export_id")) if value}
        requested = export_id or current_id or project.get("last_successful_export_id")
        if requested not in allowed or not isinstance(requested, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", requested):
            raise KeyError("当前项目还没有可下载的录音。")
        if requested == current_id:
            exported = current
        else:
            base = safe_child(self.store.directory(project["id"]) / "exports", requested)
            exported = read_json(safe_child(base, "export.json"))
            exported = {**exported, "export_id": requested}
        snapshot = exported.get("source_snapshot")
        if isinstance(snapshot, dict):
            items = [QuestionItem.model_validate(raw) for raw in snapshot.get("items", [])]
            settings = GenerationSettings.model_validate(snapshot.get("settings", {}))
            tracks = exported.get("tracks", [])
            if not items or len(items) != len(tracks) or [item.id for item in items] != [row.get("id") for row in tracks]:
                raise ValueError("历史成品缺少完整题目记录，不能安全下载。")
            for item, track in zip(items, tracks):
                mode = effective_settings(item, settings).mode
                if (track.get("question") != item.question or track.get("cues", []) != item.cues
                        or track.get("answer", "") != (item.answer if mode == "qa" else "")
                        or track.get("mode", "qa") != mode):
                    raise ValueError("历史成品的题目记录不一致。")
            version = snapshot.get("spoken_text_version", LEGACY_SPOKEN_TEXT_VERSION)
            self._limits(items, settings, spoken_text_version=version)
        else:
            self.validate_published_export({**project, "exports": exported})
        return exported

    @staticmethod
    def export_is_stale(project, exported):
        snapshot = exported.get("source_snapshot")
        if not isinstance(snapshot, dict):
            return bool(project.get("export_settings_changed"))
        selected_ids = [row.get("id") for row in snapshot.get("items", [])]
        current = {row["id"]: row for row in project.get("items", [])}
        settings = GenerationSettings.model_validate(snapshot.get("settings", {}))
        version = snapshot.get("spoken_text_version", LEGACY_SPOKEN_TEXT_VERSION)
        reading_changed = any(
            synthesis_signature(QuestionItem.model_validate(raw), settings, spoken_text_version=version)
            != synthesis_signature(QuestionItem.model_validate(raw), settings)
            for raw in snapshot.get("items", []))
        return (any(current.get(row["id"]) != row for row in snapshot.get("items", []))
                or any(sid not in current for sid in selected_ids)
                or snapshot.get("settings") != project.get("settings")
                or exported.get("export_options", ExportOptions.legacy().model_dump()) != project_export_options(project).model_dump()
                or reading_changed)

    def _export_selection(self, project, job):
        """Recheck the complete compilation, including inherited and recovered tracks."""
        items = self._project_items(project)
        settings = GenerationSettings.model_validate(project["settings"])
        if job.get("mode") != "auto" or settings.mode != "auto":
            raise ValueError("任务的录音模式已变化，请重新生成。")
        if "settings" in job and audio_settings(job["settings"]) != audio_settings(settings):
            raise ValueError("任务设置已变化，请重新生成。")
        options = ExportOptions.model_validate(job.get("export_options", ExportOptions.legacy().model_dump()))
        revision_project = {**project, "export_options": options.model_dump()}
        if job.get("revision") != self.store.revision(revision_project, self.config.get("sha256") if self.config else None):
            raise ValueError("任务内容已变化，请重新生成。")
        selected = self._selection(items, job.get("export_item_ids", job["item_ids"]))
        if "settings" in job:
            requested = GenerationSettings.model_validate(job["settings"])
            if any(unanswered_wait_seconds(item, requested) != unanswered_wait_seconds(item, settings)
                   for item in selected):
                raise ValueError("任务等待设置已变化，请重新生成相关题目。")
        self._limits(selected, settings)
        self._records(job.get("records", {}), selected, settings)
        return [job["records"][item.id] for item in selected]

    def _plan(self, p, ids=None, force=False, resume=False):
        all_items = self._project_items(p)
        settings = GenerationSettings.model_validate(p["settings"]).model_copy(update={"mode": "auto"})
        options = (ExportOptions.model_validate(p.get("job", {}).get("export_options", ExportOptions.legacy().model_dump()))
                   if resume else project_export_options(p))
        if resume:
            ids = p.get("job", {}).get("item_ids")
            if not ids:
                raise ValueError("没有可恢复的任务。")
        ids = [x.id for x in all_items] if ids is None else ids
        selected = self._selection(all_items, ids)
        self._limits(selected, settings)
        if not self.config:
            raise ValueError("本地模型尚未配置，请使用完整运行包。")
        export_ids = [x.id for x in selected]
        range_changed = False
        standalone = False
        fallback_range = False
        if resume:
            export_ids = p.get("job", {}).get("export_item_ids", ids)
            if not set(ids).issubset(export_ids):
                raise ValueError("恢复任务的导出题目编号无效。")
        elif force and len(selected) == 1:
            known = p.get("last_export_item_ids")
            if not known and isinstance(p.get("exports"), dict):
                tracks = p["exports"].get("tracks", [])
                if tracks and all(isinstance(row, dict) and row.get("id") for row in tracks):
                    known = [row["id"] for row in tracks]
            previous = known or p.get("last_selection", [])
            if selected[0].id in previous:
                fallback_range = not bool(known)
                valid_ids = {item.id for item in all_items}
                export_ids = [sid for sid in previous if sid in valid_ids]
                range_changed = len(export_ids) != len(previous)
            elif previous:
                standalone = True
        export_items = self._selection(all_items, export_ids)
        export_ids = [x.id for x in export_items]
        self._limits(export_items, settings)
        inherited, regenerate = {}, set(ids)
        signature = model_signature(self.config)
        model_upgrade = False
        reading_changes = set()
        for item in export_items:
            record = p.get("records", {}).get(item.id)
            if record and record.get("model_signature") != signature:
                model_upgrade = True
            if isinstance(record, dict):
                old_version = record.get("spoken_text_version", LEGACY_SPOKEN_TEXT_VERSION)
                if (record_matches(record, item, settings, signature, spoken_text_version=old_version)
                        and not record_matches(record, item, settings, signature)):
                    reading_changes.add(item.id)
            if item.id in regenerate:
                continue
            if (isinstance(record, dict) and record_matches(record, item, settings, signature)
                    and (not record.get("track_path") or Path(record["track_path"]).is_file())):
                inherited[item.id] = record
            else:
                regenerate.add(item.id)
        items = [item for item in export_items if item.id in regenerate]
        cache_root = self.store.directory(p["id"]) / "cache"
        from .engine import read_speech_cache
        forced_ids = set(ids) if force and not resume else set()
        work_dirs = {}
        for item in items:
            default_dir = cache_root / cache_key(item, settings, self.config)
            chosen_dir = default_dir
            if item.id not in forced_ids and not read_speech_cache(default_dir, item, settings, signature, config=self.config):
                rec = p.get("records", {}).get(item.id)
                if isinstance(rec, dict):
                    src = rec.get("speech_track_path") or rec.get("track_path")
                    if src:
                        try:
                            existing_dir = Path(src).parent
                            if existing_dir.resolve().is_relative_to(cache_root.resolve()):
                                if read_speech_cache(existing_dir, item, settings, signature, config=self.config):
                                    chosen_dir = existing_dir
                        except (OSError, ValueError):
                            pass
            work_dirs[item.id] = str(chosen_dir)
        # Read metadata and hashes only: no session or GPU is initialized here.
        misses = [item.id for item in items if item.id in forced_ids or not read_speech_cache(
            Path(work_dirs[item.id]), item, settings, signature, config=self.config)]
        expanded = bool(set(misses) - {item.id for item in selected})
        uncertain = range_changed or bool(fallback_range and len(export_ids) > 1)
        changed_reading_count = len(reading_changes.intersection(misses))
        revision_project = {**p, "export_options": options.model_dump()}
        revision = content_sha({"source": self.store.revision(revision_project, self.config.get("sha256")),
                                "selection": ids, "export_ids": export_ids,
                                "generate_ids": misses, "range_uncertain": uncertain,
                                "last_job": p.get("job", {}).get("id"),
                                "force": bool(force), "resume": bool(resume)})
        public = {"revision": revision, "selected_count": len(selected),
                  "generate_count": len(misses), "reusable_count": len(export_items) - len(misses),
                  "export_count": len(export_items), "model_upgrade": model_upgrade,
                  "spoken_text_version": SPOKEN_TEXT_VERSION,
                  "spoken_text_upgrade": bool(changed_reading_count),
                  "spoken_text_changed_count": changed_reading_count,
                  "requires_confirmation": expanded or uncertain,
                  "range_uncertain": uncertain,
                  "standalone_export": standalone,
                  "export_options": options.model_dump(),
                  "export_item_ids": export_ids, "generate_item_ids": misses,
                  "reason": ("旧项目的最近成功合集范围需要核对，请确认以下更新范围。" if uncertain else
                             "模型已更新，需要使用完整精度模型重新生成合集中的旧录音。" if model_upgrade else
                             f"读音规则已更新，{changed_reading_count} 题需按新读法更新。本次共生成 {len(misses)} 题、复用 {len(export_items) - len(misses)} 题。" if changed_reading_count else
                             "合集中的其他录音也已失效，需要同时更新。" if expanded else
                             "本题不在最近成功的合集中，本次只导出这一题，不追加到原全集；旧成品保留。" if standalone else "")}
        return public, all_items, items, export_items, inherited, work_dirs, settings, misses

    def preview(self, project_id, ids=None, force=False, resume=False):
        with self.lock, self.store.lock:
            return self._plan(self.store.load(project_id), ids, force, resume)[0]

    def start(self, project_id: str, ids: list[str] | None = None, force=False, resume=False,
              expected_revision=None, confirm_regeneration=False):
        with self.lock, self.store.lock:
            if self.closed or self._shutting_down:
                raise ValueError("软件正在退出，请重新打开后再开始生成。")
            if self.is_busy:
                raise ValueError("已有任务正在生成，请先完成或取消。")
            if self._worker_shutdown_failed:
                raise ValueError("原合成进程未能退出，请重启软件后继续。已完成内容保留。")
            p = self.store.load(project_id)
            plan, all_items, items, export_items, inherited, work_dirs, settings, misses = self._plan(p, ids, force, resume)
            if expected_revision is not None and expected_revision != plan["revision"]:
                raise ValueError("预检后项目或选题已变化，请重新检查生成范围。")
            if plan["requires_confirmation"] and (not confirm_regeneration or expected_revision != plan["revision"]):
                raise ValueError(("模型已更新。" if plan["model_upgrade"] else "") +
                                 f'本次需要生成 {plan["generate_count"]} 题、更新 {plan["export_count"]} 题合集，请先确认生成范围。')
            job_id = uuid.uuid4().hex
            export_ids = [x.id for x in export_items]
            free = shutil.disk_usage(self.store.root).free
            options = ExportOptions.model_validate(plan["export_options"])
            miss_set = set(misses)
            disk_estimate = estimate_disk_space(
                export_items, settings, options,
                speech_items=[x for x in export_items if x.id in miss_set])
            if free < disk_estimate["required_bytes"]:
                needed_mib = math.ceil(disk_estimate["required_bytes"] / 1_048_576)
                raise ValueError(f"磁盘可用空间不足，本次录音及等待、所选 MP3 和 ZIP 预计需要约 {needed_mib} MiB，请释放空间后重试。")
            p["settings"] = settings.model_dump()
            previous_export = p.get("exports")
            if isinstance(previous_export, dict) and previous_export.get("export_id"):
                p["last_successful_export_id"] = previous_export["export_id"]
            if not p.get("last_export_item_ids") and isinstance(p.get("exports"), dict):
                tracks = p["exports"].get("tracks", [])
                known_ids = {item.id for item in all_items}
                track_ids = [row.get("id") for row in tracks if isinstance(row, dict)]
                if (track_ids and len(track_ids) == len(tracks) and len(set(track_ids)) == len(track_ids)
                        and set(track_ids).issubset(known_ids)):
                    p["last_export_item_ids"] = track_ids
            job = {"id": job_id, "status": "queued", "item_ids": [x.id for x in items],
                   "export_item_ids": export_ids, "mode": settings.mode, "settings": settings.model_dump(),
                   "export_options": options.model_dump(),
                   "spoken_text_version": SPOKEN_TEXT_VERSION,
                   "execution_profile": dict(self.profile),
                   "progress": {"done": 0, "total": len(items)}, "message": "等待本地模型",
                   "started_at": now(), "records": inherited, "force": bool(force),
                   "disk_estimate": disk_estimate, "generation_plan": plan,
                   "attempt_id": 0,
                   "revision": self.store.revision({**p, "export_options": options.model_dump()}, self.config.get("sha256"))}
            work = {item.id: speech_work(item, settings) for item in export_items}
            silence_frames = sum((settings.pause_seconds if effective_settings(item, settings).mode == "qa"
                                  else unanswered_wait_seconds(item, settings)) * RATE for item in export_items)
            silence_frames += sum(unanswered_wait_seconds(item, settings) == 0 for item in export_items[:-1]) * RATE
            self.estimator = JobEstimate({key: work[key] for key in misses}, self.history,
                                         export_characters=sum(row["characters"] for row in work.values()),
                                         export_silence_frames=silence_frames,
                                         export_options=options)
            self._estimate(job)
            # Do not expose an obsolete record while its replacement is queued;
            # its immutable cache files remain available for a later reuse.
            regenerated_ids = {item.id for item in items}
            for item in all_items:
                record = p.get("records", {}).get(item.id)
                if record and not record_matches(record, item, settings):
                    if (item.id not in regenerated_ids and record_matches(record, item, settings,
                            spoken_text_version=record.get("spoken_text_version", LEGACY_SPOKEN_TEXT_VERSION))):
                        continue
                    p["records"].pop(item.id, None)
            p["job"], p["exports"] = job, None
            p["last_selection"] = export_ids
            self.store.save(p)
            request = {"job_id": job_id, "attempt_id": 0, "items": [x.model_dump() for x in items],
                       "settings": settings.model_dump(), "work_dirs": work_dirs,
                       "edition": self.store.edition, "force": bool(force),
                       "execution_profile": dict(self.profile),
                       "force_item_ids": [x.id for x in items if ids is None or x.id in ids] if force and not resume else []}
            self._live_export_progress = None
            self.cancel_event.clear()
            self.active = (project_id, job_id)
            try:
                self._dispatch(request)
            except Exception as exc:
                self.cancel_event.set()
                message = "无法启动本地合成进程，请重试；已完成内容保留。"
                try:
                    self._stop_worker()
                except Exception:
                    message = "合成进程未能正常启动或停止，请退出软件后重开；已完成内容保留。"
                self._failure(message, (project_id, job_id))
                raise ValueError(message) from exc
            return job

    def _dispatch(self, request):
        self._request = request
        now_mono = time.monotonic()
        self._segment_started = now_mono
        self._last_worker_activity = now_mono
        self._ensure_worker()
        self.requests.put(request)

    def cancel(self, project_id):
        with self.lock, self.store.lock:
            p = self.store.load(project_id)
            if self.active and self.active[0] == project_id:
                self.cancel_event.set()
                p["job"].update(status="cancelling", message="正在取消，当前句完成后停止。")
                self._estimate(p["job"], "cancelling")
                self.store.save(p)
            return p["job"]

    def _cancel_active(self, expected=None):
        if self.active and (expected is None or self.active == expected):
            with self.store.lock:
                p = self.store.load(self.active[0])
                p["job"].update(status="cancelled", message="任务已取消，已完成内容保留。", ended_at=now())
                self._estimate(p["job"], "cancelled")
                self.store.save(p)
            self.active = None
            self._segment_started = None

    def _stop_worker(self):
        worker = self.worker
        self.worker = None
        if worker and worker.is_alive():
            worker.terminate()
            worker.join(timeout=2)
            if worker.is_alive():
                worker.kill()
                worker.join(timeout=2)
            if worker.is_alive():
                self.worker = worker
                self._worker_shutdown_failed = True
                raise RuntimeError("无法结束原合成进程，已停止自动重试。请退出软件后重开，已完成内容保留。")
        # A terminated queue writer can corrupt its pipe. New attempts get new
        # pipes as well as an attempt id, preventing stale records from winning.
        old_requests, old_responses = self.requests, self.responses
        self.requests, self.responses = self.ctx.Queue(), self.ctx.Queue()
        for q in (old_requests, old_responses):
            try:
                q.cancel_join_thread()
                q.close()
            except (OSError, ValueError):
                pass

    def _check_worker_health(self):
        if self.preview_active:
            if self._worker_shutdown_failed:
                return
            value = self.previews[self.preview_active]
            dead = self.worker is not None and not self.worker.is_alive()
            timed_out = time.monotonic() - value["started"] > PREVIEW_TIMEOUT_SECONDS
            if dead or timed_out:
                # Do not release mutual exclusion until the process really exits.
                try:
                    self._stop_worker()
                except Exception as exc:
                    value.update(status="failed", error=str(exc), message="试听进程未能停止，请退出软件后重开。")
                    return
                self._finish_pronunciation_preview("failed", "短词试听超时，请重试。" if timed_out else "试听进程意外退出，请重试。")
            return
        if not self.active or self.exporting == self.active:
            return
        dead = self.worker is not None and not self.worker.is_alive()
        anchor = self._segment_started if self._segment_started is not None else self._last_worker_activity
        timed_out = anchor is not None and time.monotonic() - anchor > SEGMENT_TIMEOUT_SECONDS
        if dead or timed_out:
            error = "单段语音生成超时，已完成内容保留。" if timed_out else "合成进程意外退出，已完成内容保留。"
            self._stop_worker()
            if self.cancel_event.is_set():
                self._cancel_active()
            else:
                self._failure(error)

    def _monitor(self):
        while not self.closed:
            try:
                message = self.responses.get(timeout=.5)
            except queue.Empty:
                with self.lock:
                    try:
                        self._check_worker_health()
                    except Exception as exc:
                        self._failure(str(exc))
                continue
            except (ValueError, OSError, EOFError, pickle.UnpicklingError):
                if self.closed:
                    return
                time.sleep(.1)
                with self.lock:
                    try:
                        self._check_worker_health()
                        if self.preview_active or (self.active and self.exporting != self.active):
                            self._stop_worker()
                            if self.preview_active:
                                self._finish_pronunciation_preview("failed", "试听进程通信异常，请重试。")
                            elif self.active:
                                self._failure("合成进程通信异常，已完成内容保留。")
                    except Exception as exc:
                        self._failure(str(exc))
                continue
            try:
                with self.lock:
                    self._last_worker_activity = time.monotonic()
                    if self._preview_message(message):
                        continue
                    if not self.active or message["job_id"] != self.active[1]:
                        continue
                    project_id, _ = self.active
                    with self.store.lock:
                        p = self.store.load(project_id)
                        job = p["job"]
                        if message.get("attempt_id", 0) != job.get("attempt_id", 0):
                            continue
                        event = message["event"]
                        if isinstance(message.get("execution_profile"), dict) and message["execution_profile"].get("provider"):
                            self.profile = dict(message["execution_profile"])
                        if event == "loading":
                            self._segment_started = time.monotonic()
                            if not self.cancel_event.is_set():
                                job.update(status="loading", message="正在加载完整精度语音模型…")
                            if self.estimator:
                                self.estimator.stage("loading")
                        elif event == "segment_start":
                            self._segment_started = time.monotonic()
                            if self.estimator and message.get("stage") == "inference":
                                self.estimator.segment_start(message["item_id"], message.get("characters", 0))
                        elif event == "segment_end":
                            self._segment_started = None
                            if message.get("success") and not self.cancel_event.is_set():
                                timing = job.setdefault("timings", {})
                                key = "load_seconds" if message.get("stage") == "load" else "speech_seconds"
                                timing[key] = timing.get(key, 0) + max(0, message.get("elapsed_seconds", 0))
                            if self.estimator and message.get("stage") == "inference" and not self.cancel_event.is_set():
                                self.estimator.segment_end(message["item_id"], message.get("success", False),
                                    characters=message.get("characters", 0), elapsed_seconds=message.get("elapsed_seconds", 0),
                                    frames=message.get("frames", 0))
                        elif event == "stage":
                            self._segment_started = None
                            if self.estimator:
                                self.estimator.stage(message.get("stage", "processing"))
                        elif event == "progress":
                            if not self.cancel_event.is_set():
                                idx = next((i for i, x in enumerate(p["items"], 1) if x["id"] == message["item_id"]), None)
                                kind_label = {"question": "问题", "answer": "回答", "cues": "提示点"}.get(message.get("kind"), "内容")
                                item_label = f"第 {idx} 题" if idx else message["item_id"]
                                job.update(status="running", current_item=message["item_id"],
                                    progress={"done": message["done"], "total": len(job["item_ids"])},
                                    message=f'正在合成{item_label} · {kind_label}（{message["segment"]}/{message["segments"]}）')
                        elif event == "record":
                            rec = message["record"]
                            # Metadata may have changed while audio content was reused.
                            current = next(x for x in p["items"] if x["id"] == rec["id"])
                            if rec["id"] not in job["item_ids"]:
                                raise ValueError("合成进程返回了未选择的题目。")
                            settings = GenerationSettings.model_validate(p["settings"])
                            self._records({rec["id"]: rec}, [QuestionItem.model_validate(current)], settings)
                            rec.update(topic=current["topic"], part=current["part"])
                            p["records"][rec["id"]] = rec
                            job["records"][rec["id"]] = rec
                            self._segment_started = None
                            if self.estimator:
                                self.estimator.item_complete(rec["id"])
                            timing = job.setdefault("timings", {})
                            key = "cache_work_seconds" if message["cached"] else "item_work_seconds"
                            timing[key] = timing.get(key, 0) + max(0, message.get("work_seconds", 0))
                            job.update(progress={"done": message["done"], "total": len(job["item_ids"])},
                                       message="已复用缓存" if message["cached"] else "已保存当前题音频")
                        elif event in {"failed", "cancelled"}:
                            event = "cancelled" if self.cancel_event.is_set() else event
                            job.update(status=event, message=message.get("error") if event == "failed" else "任务已取消，可继续生成。",
                                       error=message.get("error"), ended_at=now())
                            self._estimate(job, event)
                            self.active = None
                            self._segment_started = None
                            self._last_worker_activity = None
                        elif event == "done":
                            self._segment_started = None
                            self._last_worker_activity = None
                            if self.cancel_event.is_set():
                                job.update(status="cancelled", message="任务已取消，已完成内容已保存。")
                                self._estimate(job, "cancelled")
                                self.active = None
                            else:
                                job.update(status="exporting", message="正在打包 MP3、字幕和播放目录…")
                                if self.estimator:
                                    self.estimator.stage("export_validate")
                        self._estimate(job)
                        self.store.save(p)
                    if event == "done" and self.active and self.exporting != self.active:
                        self.exporting = self.active
                        t = threading.Thread(target=self._export_safe, args=self.active, daemon=True)
                        self._export_thread = t
                        t.start()
            except Exception as exc:
                with self.lock:
                    if self.preview_active:
                        try:
                            self._finish_pronunciation_preview("failed", "试听处理失败，请重试。")
                        except Exception:
                            self.preview_active = None
                    self._failure(str(exc))

    def _prune_old_exports(self, base: Path, keep_id: str) -> None:
        if not io_path(base).is_dir():
            return
        for entry in list(base.iterdir()):
            name = entry.name
            if name == keep_id or name == keep_id + ".zip":
                continue
            if re.fullmatch(r"[a-f0-9]{32}(?:\.zip)?", name):
                if entry.is_dir():
                    _remove_tree_best_effort(entry)
                else:
                    try:
                        clear_readonly(entry)
                        remove_file_retry(entry, timeout=0.6)
                    except OSError:
                        pass

    def _export_safe(self, project_id, expected_job_id):
        base = self.store.directory(project_id) / "exports"
        final = base / expected_job_id
        archive = base / (expected_job_id + ".zip")
        try:
            self._export(project_id, expected_job_id)
        except Cancelled:
            _remove_tree_best_effort(final)
            try:
                remove_file_retry(archive, timeout=0.6)
            except OSError:
                pass
            with self.lock, self.store.lock:
                if self.active == (project_id, expected_job_id):
                    try:
                        p = self.store.load(project_id)
                        if p["job"]["id"] == expected_job_id:
                            p["job"].update(status="cancelled", message="任务已取消，可继续生成。", ended_at=now())
                            self._estimate(p["job"], "cancelled")
                            p["exports"] = None
                            self.store.save(p)
                    except OSError:
                        logging.getLogger(__name__).exception("Unable to persist export cancellation")
                    self.active = None
        except Exception as exc:
            _remove_tree_best_effort(final)
            try:
                remove_file_retry(archive, timeout=0.6)
            except OSError:
                pass
            with self.lock:
                self._failure(str(exc), (project_id, expected_job_id))
        finally:
            with self.lock:
                if self.exporting == (project_id, expected_job_id):
                    self.exporting = None
                if self._export_thread is threading.current_thread():
                    self._export_thread = None

    def _export(self, project_id, expected_job_id=None):
        from .exporter import export_project
        p = self.store.load(project_id)
        job = p["job"]
        expected_job_id = expected_job_id or job["id"]
        if job["id"] != expected_job_id:
            raise Cancelled()

        def check_cancel():
            # Bind a background export to one immutable job identity. An older
            # thread must never publish into or fail a subsequently started job.
            with self.lock:
                if (self.closed or self.cancel_event.is_set()
                        or self.active != (project_id, expected_job_id)):
                    raise Cancelled()

        check_cancel()
        records = self._export_selection(p, job)
        options = ExportOptions.model_validate(job.get("export_options", ExportOptions.legacy().model_dump()))
        with self.lock:
            check_cancel()
            if self.estimator:
                frames = sum(record["duration_frames"] for record in records)
                full_frames = frames + sum(not record.get("response_wait_frames", 0) for record in records[:-1]) * RATE
                layouts = int(options.include_full) + int(options.include_segments)
                self.estimator.export_begin(frames, full_frames if options.include_full else 0,
                    (frames + layouts * full_frames) / RATE * 16000,
                    segment_frames=full_frames if options.include_segments else 0)

        last_progress = {"at": 0., "stage": None}
        def progress(value):
            check_cancel()
            current = time.monotonic()
            with self.lock:
                check_cancel()
                self._live_export_progress = dict(value)
                if self.estimator:
                    self.estimator.export_progress(**value)
                if (last_progress["stage"] == value["stage"] and value["done"] < value["total"]
                        and current - last_progress["at"] < 5):
                    return
                last_progress.update(at=current, stage=value["stage"])
            with self.lock, self.store.lock:
                check_cancel()
                current_project = self.store.load(project_id)
                if current_project["job"]["id"] != expected_job_id:
                    raise Cancelled()
                current_project["job"]["export_progress"] = value
                self._estimate(current_project["job"])
                self.store.save(current_project)
        base = self.store.directory(project_id) / "exports"
        # A new UUID makes this directory private to one task. Publish only by
        # atomically saving project.json after every file and ZIP is complete.
        # Windows scanners/codec handles can deny renaming an entire directory.
        final = base / expected_job_id
        previous_id = p.get("last_successful_export_id")
        reuse_dir = (safe_child(base, previous_id) if isinstance(previous_id, str)
                     and re.fullmatch(r"[a-f0-9]{32}", previous_id) else None)
        result = export_project(final, p["name"], records, check_cancel=check_cancel, progress=progress,
                                export_options=options.model_dump(), reuse_export_dir=reuse_dir)
        result["execution"] = {"profile": job.get("execution_profile")}
        result["spoken_text_version"] = SPOKEN_TEXT_VERSION
        selected_ids = job.get("export_item_ids", job["item_ids"])
        selected_sources = self._selection(self._project_items(p), selected_ids)
        result["source_snapshot"] = {"items": [item.model_dump() for item in selected_sources],
                                     "settings": job["settings"], "export_options": options.model_dump(),
                                     "spoken_text_version": SPOKEN_TEXT_VERSION}
        from .paths import atomic_json
        if "export.json" in result["files"]:
            atomic_json(final / "export.json", result)
        check_cancel()
        archive = base / (job["id"] + ".zip")
        archive_files = [path for path in sorted(io_path(final).rglob("*")) if path.is_file()]
        archive_total = sum(path.stat().st_size for path in archive_files)
        archive_done = 0
        progress({"stage": "zip", "done": 0, "total": archive_total, "unit": "bytes", "files_done": 0,
                  "files_total": len(archive_files)})
        with zipfile.ZipFile(io_path(archive), "w", zipfile.ZIP_DEFLATED, compresslevel=3) as out:
            for number, path in enumerate(archive_files, 1):
                check_cancel()
                rel_name = path.relative_to(io_path(final)).as_posix()
                # MP3 audio is already compressed; ZIP_STORED avoids wasting CPU for ~0% savings.
                info = zipfile.ZipInfo(rel_name)
                info.compress_type = zipfile.ZIP_STORED if path.suffix.lower() == ".mp3" else zipfile.ZIP_DEFLATED
                with path.open("rb") as source, out.open(info, "w", force_zip64=True) as target:
                    for block in iter(lambda: source.read(1 << 20), b""):
                        check_cancel()
                        target.write(block)
                        archive_done += len(block)
                        progress({"stage": "zip", "done": min(archive_done, archive_total - 1), "total": archive_total,
                                  "unit": "bytes", "files_done": number - 1, "files_total": len(archive_files)})
        progress({"stage": "zip", "done": archive_total, "total": archive_total, "unit": "bytes",
                  "files_done": len(archive_files), "files_total": len(archive_files)})
        with self.lock, self.store.lock:
            check_cancel()
            p = self.store.load(project_id)
            if p["job"].get("id") != expected_job_id:
                raise Cancelled()
            self._export_selection(p, p["job"])
            p["exports"] = {**result, "export_id": expected_job_id, "zip_bytes": io_path(archive).stat().st_size}
            p["last_successful_export_id"] = expected_job_id
            p["export_settings_changed"] = project_export_options(p) != options
            p["last_export_item_ids"] = list(p["job"]["export_item_ids"])
            p.pop("last_export_range_uncertain", None)
            p["job"].update(status="completed", message="录音与字幕已完成，可以播放或下载。", ended_at=now())
            self._estimate(p["job"], "completed")
            self.store.save(p)
            self.active = None
            self._live_export_progress = None
        # Prune superseded historical exports after the new export is durably published.
        self._prune_old_exports(base, expected_job_id)

    def _failure(self, error, expected=None):
        if self.active and (expected is None or self.active == expected):
            project_id, job_id = self.active
            try:
                with self.store.lock:
                    p = self.store.load(project_id)
                    if p["job"].get("id") == job_id:
                        p["job"].update(status="failed", error=error, message=error, ended_at=now())
                        self._estimate(p["job"], "failed")
                        self.store.save(p)
            except (OSError, KeyError, ValueError):
                logging.getLogger(__name__).exception("Unable to persist failed job state")
            finally:
                self.active = None
                self._segment_started = None
                self._last_worker_activity = None

    def close(self):
        with self.lock:
            if self.closed or self._closing:
                return
            self._closing = True
            self._shutting_down = True
            self.closed = True
            export_thread = self._export_thread
            worker = self.worker
            requests_q = self.requests
            responses_q = self.responses
        self.cancel_event.set()
        self.deletions.close()
        if export_thread and export_thread is not threading.current_thread():
            export_thread.join(timeout=2)
        try:
            self.history.save()
        except OSError:
            logging.getLogger(__name__).warning("Unable to save timing history on close")
        if worker and worker.is_alive():
            try:
                requests_q.put(None)
            except (OSError, ValueError):
                pass
            worker.join(timeout=3)
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=3)
        # Finish the queue reader before multiprocessing handles are finalized.
        if threading.current_thread() is not self.monitor:
            self.monitor.join(timeout=1.5)
        for q in (requests_q, responses_q):
            try:
                q.cancel_join_thread()
                q.close()
            except (OSError, ValueError):
                pass
        try:
            self._cleanup_previews(startup=True)
        except (OSError, ValueError):
            pass
