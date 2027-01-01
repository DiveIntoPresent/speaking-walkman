from __future__ import annotations

from contextlib import asynccontextmanager
import hmac
import json
import os
from pathlib import Path
import platform
import re
import shutil
import threading
import sys
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .build_info import EDITION, VERSION
from .domain import ExportOptions, GenerationSettings, QuestionItem, project_export_options
from .engine import selected_model, record_matches, model_signature
from .exporter import _safe_name
from .updates import UpdateManager, https_url
from .migration import preview_migration, migrate_legacy
from .limits import TRIAL_LIMITS, FULL_ITEM_LIMIT, readiness
from .paths import default_data_root, io_path, is_reparse, is_unc_path, resource_root, safe_child, file_sha, read_json
from .service import JobService
from .store import InvalidContent, ProjectStore

_MEDIA_PATH_RE = re.compile(
    r"^/api/projects/[a-f0-9]{32}/(?:audio/[A-Za-z0-9_-]+|export|files/.+|exports/[a-f0-9]{32}/(?:files/.+|archive)|pronunciation-previews/[a-f0-9]{32}/audio)$"
    r"|^/api/voice-samples/(?:af_heart|am_michael)$"
    r"|^/api/support-qr/(?:wechat|alipay)$"
)
_SUPPORT_QR_CHANNELS = (("wechat", "微信赞赏"), ("alipay", "支付宝支持"))
_SUPPORT_QR_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
_PUBLISHED_EXTENSIONS = frozenset({".mp3", ".lrc", ".txt", ".html", ".json"})
_EXPORT_HTML_CSP = (
    "sandbox allow-scripts allow-downloads; default-src 'none'; "
    "media-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'none'"
)


class PronunciationSyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(min_length=1, max_length=200)
    replacement: str = Field(min_length=1, max_length=200)


class SaveExportFolderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    destination: str = Field(min_length=1, max_length=2048)
    open_folder: bool = True


class PreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=2_000_000)
    # Accepted only for old clients; all new previews/jobs use automatic content.
    mode: Literal["auto", "qa", "questions"] = "auto"


class CreateInput(PreviewInput):
    name: str = Field(default="我的口语问答", max_length=200)
    settings: GenerationSettings | None = None
    export_options: ExportOptions | None = None


class UpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=200)
    text: str | None = Field(default=None, max_length=2_000_000)
    items: list[dict[str, Any]] | None = None
    settings: dict[str, Any] | None = None
    export_options: ExportOptions | None = None


class JobInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_ids: list[str] | None = None
    force: bool = False
    expected_revision: str | None = Field(default=None, max_length=128)
    confirm_regeneration: bool = False


class JobPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_ids: list[str] | None = None
    force: bool = False
    resume: bool = False


class ResumeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: str | None = Field(default=None, max_length=128)
    confirm_regeneration: bool = False


class UpdatePreferencesInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    automatic: bool


class MigrationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(min_length=1, max_length=2048)


class PronunciationPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: str = Field(min_length=1, max_length=64)
    draft: QuestionItem
    source: str = Field(min_length=1, max_length=200)
    replacement: str = Field(min_length=1, max_length=200)
    variant: Literal["original", "adjusted"]
    voice_role: Literal["question", "answer"]
    settings: GenerationSettings
    client_revision: str = Field(min_length=1, max_length=128)


def create_app(data_dir: Path | None = None, token: str = "", edition: str | None = None,
               model_config: dict | None = None, on_shutdown=None, port: int | None = None,
               release_config: dict | None = None):
    if not token or len(token) < 20:
        raise ValueError("启动令牌无效。")
    if edition not in {None, "trial", "full"}:
        raise ValueError("版本配置无效。")
    data_dir = Path(data_dir) if data_dir else default_data_root()
    if release_config is None:
        try:
            release_config = read_json(resource_root() / "release-config.json")
        except (OSError, ValueError):
            release_config = {}
    if not isinstance(release_config, dict):
        release_config = {}
    dist_cfg = release_config.get("distribution") if isinstance(release_config.get("distribution"), dict) else {}
    free_open_source = dist_cfg.get("mode", "free_open_source") == "free_open_source"
    updates_cfg = release_config.get("updates") if isinstance(release_config.get("updates"), dict) else {}
    updates = UpdateManager(data_dir, updates_cfg, VERSION)
    model_error = None
    if model_config is None:
        try:
            model_config = selected_model()
        except OSError:
            model_error = "本地语音模型文件缺失或无法读取，请使用完整安装包重新安装。"
        except (ValueError, KeyError) as exc:
            model_error = str(exc)
    resolved_edition = edition if edition is not None else "full"
    store = ProjectStore(data_dir / "projects", resolved_edition)
    service = JobService(store, model_config)

    @asynccontextmanager
    async def lifespan(app):
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            updates.startup()
        yield
        service.close()

    app = FastAPI(title="口语随身听制作器", version=VERSION, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.service = store, service
    app.state.updates = updates
    app.state.free_open_source = free_open_source

    class _BodyLimitMiddleware:
        def __init__(self, inner, limit: int = 8_500_000):
            self.inner, self.limit = inner, limit

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                await self.inner(scope, receive, send)
                return
            received = 0
            async def limited_receive():
                nonlocal received
                message = await receive()
                if message["type"] == "http.request":
                    received += len(message.get("body", b""))
                    if received > self.limit:
                        raise _BodyTooLarge()
                return message
            try:
                await self.inner(scope, limited_receive, send)
            except _BodyTooLarge:
                resp = JSONResponse({"detail": "提交内容过大，请拆分项目。"}, 413)
                await resp(scope, receive, send)

    class _BodyTooLarge(Exception):
        pass

    app.add_middleware(_BodyLimitMiddleware, limit=8_500_000)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = request.headers.get("host", "")
        if port is not None:
            if host.lower() not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                return JSONResponse({"detail": "仅允许本机页面访问。"}, 403)
        else:
            hostname = host.split(":")[0].lower()
            if hostname not in {"127.0.0.1", "localhost", "testserver"}:
                return JSONResponse({"detail": "仅允许本机页面访问。"}, 403)
        origin = request.headers.get("origin")
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme != "http" or parsed.netloc.lower() != host.lower():
                return JSONResponse({"detail": "拒绝其他网站访问本机工具。"}, 403)
        try:
            body_limit = 8_500_000
            raw_len = request.headers.get("content-length")
            if raw_len is not None:
                parsed_len = int(raw_len)
                if parsed_len < 0:
                    return JSONResponse({"detail": "请求长度无效。"}, 400)
                if parsed_len > body_limit:
                    return JSONResponse({"detail": "提交内容过大，请拆分项目。"}, 413)
        except ValueError:
            return JSONResponse({"detail": "请求长度无效。"}, 400)
        media = False
        if request.url.path.startswith("/api/"):
            supplied = request.headers.get("x-app-token", "")
            media = request.method == "GET" and bool(_MEDIA_PATH_RE.fullmatch(request.url.path))
            if media and not supplied:
                supplied = request.query_params.get("token", "") or request.cookies.get("sam_media", "")
            if not hmac.compare_digest(supplied, token):
                return JSONResponse({"detail": "页面会话已失效，请从软件重新打开。"}, 403)
        response = await call_next(request)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        query_token = request.query_params.get("token", "")
        if media and query_token and hmac.compare_digest(query_token, token):
            response.set_cookie("sam_media", token, httponly=True, samesite="strict", path="/api/projects/")
        return response

    @app.exception_handler(InvalidContent)
    async def content_error(request, exc):
        return JSONResponse({"detail": str(exc), **exc.report}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        if request.url.path.startswith("/api/migration/"):
            return JSONResponse({"detail": "请先选择或粘贴旧版 data 文件夹路径。"}, status_code=422)
        return JSONResponse({"detail": "请求参数格式不正确，请检查输入后重试。"}, status_code=422)

    @app.exception_handler(ValidationError)
    async def pydantic_error(request, exc):
        return JSONResponse({"detail": "提交的参数值无效，请检查设置或题目内容后重试。"}, status_code=400)

    @app.exception_handler(json.JSONDecodeError)
    async def json_error(request, exc):
        return JSONResponse({"detail": "数据格式损坏或无法解析。"}, status_code=400)

    @app.exception_handler(ValueError)
    async def value_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(KeyError)
    async def key_error(request, exc):
        return JSONResponse({"detail": "项目或文件不存在。"}, status_code=404)

    @app.exception_handler(OSError)
    async def storage_error(request, exc):
        message = "无法写入文件，请检查磁盘空间、目录权限及文件是否被其他程序占用。"
        return JSONResponse({"detail": message, "error_type": type(exc).__name__}, status_code=500)

    def public(p):
        p = service.refresh_estimate(p)
        # Do not disclose working paths or unneeded cache internals to the UI.
        value = {k: v for k, v in p.items() if k not in {"records", "exports", "job"}}
        actual_settings = GenerationSettings.model_validate(p.get("settings", {}))
        current_items = {item["id"]: QuestionItem.model_validate(item) for item in p["items"]}
        value["settings"] = actual_settings.model_dump()
        value["settings"]["mode"] = "auto"
        value["export_options"] = project_export_options(p).model_dump()
        value.update(readiness([QuestionItem.model_validate(item) for item in p["items"]], store.edition, "auto"))
        value["records"] = {sid: {"id": sid, "mode": r.get("mode", "qa"),
                                  "duration_seconds": r["duration_frames"] / 24000,
                                  "response_wait_frames": r.get("response_wait_frames", 0),
                                  "render_signature": r.get("render_signature"),
                                  "matches_current": sid in current_items and record_matches(
                                      r, current_items[sid], actual_settings),
                                  "reusable_for_generation": sid in current_items and record_matches(
                                      r, current_items[sid], actual_settings,
                                      model_signature(model_config) if model_config else None),
                                  "execution_profile": r.get("execution_profile"),
                                  "audio_url": f'/api/projects/{p["id"]}/audio/{sid}'}
                            for sid, r in p.get("records", {}).items()}
        value["job"] = {k: v for k, v in p["job"].items() if k != "records"}
        exports = p.get("exports")
        if not exports:
            try:
                exports = service.published_export(p)
            except (ValueError, KeyError, OSError):
                exports = None
                if p.get("last_successful_export_id"):
                    value["previous_export_unavailable"] = "旧成品仍保存在原目录，当前无法安全核对其内容，请重新导出。"
        if exports:
            prefix = (f'/api/projects/{p["id"]}/exports/{exports["export_id"]}/files/' if exports.get("export_id")
                      else f'/api/projects/{p["id"]}/files/')
            value["exports"] = {"mode": exports.get("mode", "qa"),
                "total_seconds": exports["total_seconds"], "files": exports["files"],
                **{key + "_url": prefix + quote(exports[field], safe="/")
                   for key, field in (("index", "index"), ("full_mp3", "full_mp3"), ("lrc", "lrc"), ("txt", "txt"))
                   if exports.get(field)},
                "zip_url": (f'/api/projects/{p["id"]}/exports/{exports["export_id"]}/archive' if exports.get("export_id")
                            else f'/api/projects/{p["id"]}/export'), "tracks": exports["tracks"],
                "export_options": exports.get("export_options", ExportOptions.legacy().model_dump()),
                "stale": service.export_is_stale(p, exports),
                "audio_parts": [{**part, **{key + "_url": prefix + quote(part[key], safe="/")
                                              for key in ("mp3", "lrc", "txt") if part.get(key)}}
                                for part in exports.get("audio_parts", [])]}
            if isinstance(exports.get("embedded_subtitles"), dict):
                value["exports"]["embedded_subtitles"] = exports["embedded_subtitles"]
            value["exports"]["execution"] = exports.get("execution")
        else:
            value["exports"] = None
        return value

    @app.get("/")
    def index():
        return FileResponse(resource_root() / "app/static/index.html")

    def _find_support_qr(channel: str) -> tuple[Path, str] | None:
        support_dir = resource_root() / "assets" / "support"
        for ext, mime in _SUPPORT_QR_TYPES.items():
            candidate = support_dir / f"{channel}-tip{ext}"
            if candidate.is_file():
                return candidate, mime
        return None

    def _distribution_public():
        def clean_url(key):
            raw = dist_cfg.get(key)
            return raw if https_url(raw) else None
        qr_codes = []
        for channel, label in _SUPPORT_QR_CHANNELS:
            if _find_support_qr(channel) is not None:
                qr_codes.append({"id": channel, "label": label, "url": f"/api/support-qr/{channel}"})
        return {
            "mode": "free_open_source" if free_open_source else "paid",
            "repository_url": clean_url("repository_url"),
            "author_url": clean_url("author_url"),
            "support_url": clean_url("support_url"),
            "bundles_url": clean_url("bundles_url"),
            "tip_qr_codes": qr_codes,
            "next_app_note": str(dist_cfg.get("next_app_note") or "")[:300],
        }

    @app.get("/api/info")
    def info():
        samples_dir = resource_root() / "assets" / "samples"
        runtime = service.compute_status()
        return {"version": VERSION, "edition": store.edition, "distribution": _distribution_public(),
                "voices": [
                    {"id": "af_heart", "name": "Heart · 美式女声",
                     "sample_url": "/api/voice-samples/af_heart" if (samples_dir / "af_heart.mp3").is_file() else None},
                    {"id": "am_michael", "name": "Michael · 美式男声",
                     "sample_url": "/api/voice-samples/am_michael" if (samples_dir / "am_michael.mp3").is_file() else None},
                ],
                "limits": TRIAL_LIMITS if store.edition == "trial" else {"items": FULL_ITEM_LIMIT},
                "project_item_limit": FULL_ITEM_LIMIT,
                "modes": ["auto"], "input_formats": ["txt"],
                "model": {"id": (model_config or {}).get("id"), "available": bool(model_config), "error": model_error,
                          "name": "Kokoro 完整精度 FP32", "size_mb": 325.51,
                          "quality_status": (model_config or {}).get("quality_status", "pending_user_listening")},
                "local_only": True, "cpu_only": runtime.get("mode") != "cuda", "runtime": runtime}

    @app.get("/api/support-qr/{channel}")
    def support_qr(channel: str):
        if channel not in {"wechat", "alipay"}:
            raise HTTPException(404, "打赏二维码不存在。")
        found = _find_support_qr(channel)
        if found is None:
            raise HTTPException(404, "打赏二维码尚未配置。")
        path, mime = found
        return FileResponse(path, media_type=mime)

    @app.get("/api/voice-samples/{voice_id}")
    def voice_sample(voice_id: str):
        if voice_id not in {"af_heart", "am_michael"}:
            raise HTTPException(404, "试听示例不存在。")
        path = resource_root() / "assets" / "samples" / f"{voice_id}.mp3"
        if not path.is_file():
            raise HTTPException(404, "试听示例尚未准备。")
        return FileResponse(path, media_type="audio/mpeg")

    @app.get("/api/status")
    def runtime_status():
        return service.compute_status()

    @app.get("/api/updates")
    def update_status():
        return updates.status()

    @app.put("/api/updates")
    def update_preferences(body: UpdatePreferencesInput):
        return updates.set_automatic(body.automatic)

    @app.post("/api/updates/check")
    def check_updates():
        return updates.check()

    @app.post("/api/migration/preview")
    def preview_legacy(body: MigrationInput):
        return preview_migration(Path(body.source), data_dir)

    @app.post("/api/migration/import")
    def import_legacy(body: MigrationInput):
        with service.lock, store.lock:
            if service.is_busy:
                raise HTTPException(409, "请等待当前任务结束后再导入旧版数据。")
            service.maintenance_active = True
        try:
            return migrate_legacy(Path(body.source), data_dir)
        finally:
            with service.lock:
                service.maintenance_active = False

    @app.get("/api/help-assets")
    def help_assets():
        root = resource_root() / "assets"
        return {"example": (root / "templates" / "口语问答模板.txt").read_text(encoding="utf-8-sig")}

    def bank_catalog():
        manifest = read_json(resource_root() / "assets/banks/manifest.json")
        return manifest

    @app.get("/api/banks")
    def banks():
        return bank_catalog()

    @app.get("/api/banks/{bank_id}")
    def bank_text(bank_id: str):
        entry = next((bank for bank in bank_catalog()["banks"] if bank["id"] == bank_id), None)
        if entry is None:
            raise HTTPException(404, "题库不存在。")
        path = safe_child(resource_root() / "assets/banks", entry["filename"])
        if file_sha(path) != entry["sha256"]:
            raise ValueError("内置题库文件校验失败，请重新解压完整软件包。")
        return FileResponse(path, media_type="text/plain; charset=utf-8", filename=entry["filename"])

    @app.get("/api/projects")
    def projects():
        return {"projects": store.list(), "pending_deletions": service.deletions.pending(),
                "cleanup_active": service.deletions.active}

    @app.delete("/api/projects/{pid}")
    def delete_project(pid: str):
        with service.lock, store.lock:
            if service.is_busy:
                raise HTTPException(409, "任务、试听或清理正在运行，请完成或取消后再删除项目。")
            return service.deletions.delete(pid)

    @app.post("/api/preview")
    def preview(body: PreviewInput):
        return store.preview(body.text)

    @app.post("/api/projects")
    def create(body: CreateInput):
        with service.lock, store.lock:
            if service.deletions.active or service.maintenance_active:
                raise HTTPException(409, "项目正在清理或导入，请完成后再新建。")
            project = store.create(body.name, body.text)
            changes = {}
            if body.settings is not None:
                settings = body.settings.model_copy(update={"mode": "auto"})
                changes["settings"] = settings.model_dump()
            if body.export_options is not None:
                changes["export_options"] = body.export_options.model_dump()
            if changes:
                project = store.update(project["id"], changes)
            return public(project)

    @app.get("/api/projects/{pid}")
    def get_project(pid: str):
        return public(store.load(pid))

    @app.put("/api/projects/{pid}")
    def update(pid: str, body: UpdateInput):
        with service.lock, store.lock:
            if service.is_busy:
                raise HTTPException(409, "任务或试听运行中，请完成或取消后再保存。")
            return public(store.update(pid, body.model_dump(exclude_none=True)))

    @app.post("/api/projects/{pid}/pronunciations/sync")
    def sync_pronunciation(pid: str, body: PronunciationSyncInput):
        with service.lock, store.lock:
            if service.is_busy:
                raise HTTPException(409, "任务或试听运行中，请完成或取消后再同步读音规则。")
            project, matched_count = store.sync_pronunciation(pid, body.source, body.replacement)
            return {"project": public(project), "matched_count": matched_count}

    @app.post("/api/projects/{pid}/pronunciation-previews")
    def pronunciation_preview(pid: str, body: PronunciationPreviewInput):
        return service.start_pronunciation_preview(pid, **body.model_dump())

    @app.get("/api/projects/{pid}/pronunciation-previews/{preview_id}")
    def pronunciation_preview_status(pid: str, preview_id: str):
        return service.get_pronunciation_preview(pid, preview_id)

    @app.get("/api/projects/{pid}/pronunciation-previews/{preview_id}/audio")
    def pronunciation_preview_audio(pid: str, preview_id: str):
        path = service.pronunciation_preview_audio(pid, preview_id)
        return FileResponse(path, media_type="audio/wav")

    @app.delete("/api/projects/{pid}/pronunciation-previews/{preview_id}")
    def pronunciation_preview_cancel(pid: str, preview_id: str):
        return service.cancel_pronunciation_preview(pid, preview_id)

    @app.post("/api/projects/{pid}/jobs")
    def start(pid: str, body: JobInput):
        return service.start(pid, body.item_ids, body.force,
                             expected_revision=body.expected_revision,
                             confirm_regeneration=body.confirm_regeneration)

    @app.post("/api/projects/{pid}/jobs/preview")
    def preview_job(pid: str, body: JobPreviewInput):
        return service.preview(pid, body.item_ids, body.force, body.resume)

    @app.get("/api/projects/{pid}/job")
    def job(pid: str):
        return {k:v for k,v in service.refresh_estimate(store.load(pid))["job"].items() if k != "records"}

    @app.post("/api/projects/{pid}/job/cancel")
    def cancel(pid: str):
        return service.cancel(pid)

    @app.post("/api/projects/{pid}/job/resume")
    def resume(pid: str, body: ResumeInput | None = None):
        body = body or ResumeInput()
        return service.start(pid, resume=True, expected_revision=body.expected_revision,
                             confirm_regeneration=body.confirm_regeneration)

    @app.get("/api/projects/{pid}/audio/{sid}")
    def audio(pid: str, sid: str):
        p = store.load(pid)
        rec = p.get("records", {}).get(sid)
        if not rec:
            raise HTTPException(404, "该题尚未生成。")
        rec = service.validate_audio_record(p, sid)
        path = Path(rec["track_path"]).resolve()
        if not path.is_relative_to((store.directory(pid) / "cache").resolve()) or not path.is_file():
            raise HTTPException(404, "该题缓存缺失，请重新生成。")
        return FileResponse(path, media_type="audio/wav")

    @app.get("/api/projects/{pid}/files/{relative:path}")
    def export_file(pid: str, relative: str):
        return published_file(pid, relative)

    def published_file(pid, relative, export_id=None):
        ex = service.published_export(store.load(pid), export_id)
        if relative not in ex["files"]:
            raise HTTPException(404, "导出文件不存在。")
        base = safe_child(store.directory(pid) / "exports", ex["export_id"])
        path = safe_child(base, relative)
        suffix = path.suffix.lower()
        if suffix not in _PUBLISHED_EXTENSIONS or not io_path(path).is_file():
            raise HTTPException(404, "导出文件缺失或不受支持，请重新生成。")
        if suffix in {".lrc", ".txt"}:
            return FileResponse(io_path(path), media_type="text/plain; charset=utf-8", filename=path.name)
        if suffix == ".mp3":
            return FileResponse(io_path(path), media_type="audio/mpeg", filename=path.name)
        if suffix == ".html":
            response = FileResponse(io_path(path), media_type="text/html; charset=utf-8")
            response.headers["Content-Security-Policy"] = _EXPORT_HTML_CSP
            return response
        return FileResponse(io_path(path), media_type="application/json")

    @app.get("/api/projects/{pid}/exports/{export_id}/files/{relative:path}")
    def historical_export_file(pid: str, export_id: str, relative: str):
        return published_file(pid, relative, export_id)

    @app.get("/api/projects/{pid}/export")
    def archive(pid: str):
        return published_archive(pid)

    def published_archive(pid, export_id=None):
        p = store.load(pid)
        ex = service.published_export(p, export_id)
        path = safe_child(store.directory(pid) / "exports", ex["export_id"] + ".zip")
        if not io_path(path).is_file():
            raise HTTPException(404, "导出压缩包缺失，请重新生成。")
        return FileResponse(io_path(path), media_type="application/zip",
                            filename=_safe_name(p["name"]) + "_录音与字幕.zip")

    @app.get("/api/projects/{pid}/exports/{export_id}/archive")
    def historical_archive(pid: str, export_id: str):
        return published_archive(pid, export_id)

    @app.post("/api/projects/{pid}/exports/save-to-folder")
    def save_export_to_folder(pid: str, body: SaveExportFolderInput):
        raw_dest = body.destination.strip()
        if is_unc_path(raw_dest):
            raise ValueError("不支持网络共享路径，请选择本机文件夹。")
        dest_parent = Path(raw_dest)
        if not dest_parent.is_absolute() or not dest_parent.is_dir() or is_reparse(dest_parent):
            raise ValueError("请选择本机已存在的普通文件夹。")
        dest_parent = dest_parent.resolve()
        if dest_parent == data_dir.resolve() or dest_parent.is_relative_to(data_dir.resolve()):
            raise ValueError("请不要导出到软件内部数据目录，请选择桌面或文档等外部文件夹。")
        p = store.load(pid)
        ex = service.published_export(p)
        source_dir = safe_child(store.directory(pid) / "exports", ex["export_id"])
        if not io_path(source_dir).is_dir():
            raise HTTPException(404, "导出文件缺失，请重新生成。")
        folder_base = _safe_name(p["name"]) + "_口语随身听"
        target = dest_parent / folder_base
        suffix_idx = 2
        while target.exists():
            target = dest_parent / f"{folder_base}_{suffix_idx}"
            suffix_idx += 1
        io_path(target).mkdir(parents=True, exist_ok=False)
        copied = 0
        for rel in ex["files"]:
            src = safe_child(source_dir, rel)
            if not io_path(src).is_file():
                continue
            dst = safe_child(target, rel)
            io_path(dst.parent).mkdir(parents=True, exist_ok=True)
            shutil.copy2(io_path(src), io_path(dst))
            copied += 1
        opened = False
        if body.open_folder and os.name == "nt":
            try:
                os.startfile(str(target))
                opened = True
            except OSError:
                opened = False
        return {"saved": True, "path": str(target), "file_count": copied, "opened": opened}

    @app.get("/api/diagnostics")
    def diagnostics():
        # No text, audio, username, source paths, or task error contents.
        return {"version": VERSION, "edition": store.edition, "os": platform.system(),
                "python": platform.python_version(), "cpu_only": True,
                "runtime": {k: v for k, v in service.compute_status().items()
                            if k in {"mode", "status", "profile", "job_active"}},
                "model_id": (model_config or {}).get("id"), "project_count": len(store.list()),
                "worker_running": bool(service.worker and service.worker.is_alive())}

    @app.post("/api/shutdown")
    def shutdown():
        desktop_exit = getattr(app.state, "request_desktop_exit", None)
        if desktop_exit:
            return desktop_exit(source="page")
        service.cancel_event.set()
        if on_shutdown:
            threading.Timer(.4, on_shutdown).start()
        return {"message": "正在退出，已完成内容保留。"}

    app.mount("/static", StaticFiles(directory=resource_root() / "app/static"), name="static")
    return app
