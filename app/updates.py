"""Opt-in public release checks; never send local identifiers or user content."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
import re
import ssl
import threading
import time
from urllib.request import (HTTPDefaultErrorHandler, HTTPErrorProcessor,
                            HTTPRedirectHandler, HTTPSHandler, OpenerDirector,
                            ProxyHandler, Request)
from urllib.parse import urlsplit

from packaging.version import Version, InvalidVersion
from .licensing import MAJOR, _keys, _unique_object, verify_signed_document
from .paths import atomic_json, read_json

_MAX_URL_LENGTH = 2048
_MANIFEST_LIMIT = 262144
_TOTAL_TIMEOUT_SECONDS = 10.0


def https_url(value):
    if not isinstance(value, str) or not value or len(value) > _MAX_URL_LENGTH:
        return False
    if "\\" in value or any(character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F
                            for character in value):
        return False
    try:
        parsed = urlsplit(value)
        parsed.port  # Invalid or out-of-range ports must not break startup/status.
        return (parsed.scheme == "https" and bool(parsed.hostname)
                and "@" not in parsed.netloc and not parsed.username and not parsed.password)
    except ValueError:
        return False


class _SafeRedirect(HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not https_url(newurl):
            raise ValueError("更新服务返回了不安全的地址。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _https_opener() -> OpenerDirector:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    opener = OpenerDirector()
    for handler in (ProxyHandler(), HTTPSHandler(context=context), _SafeRedirect(),
                    HTTPDefaultErrorHandler(), HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def fetch_manifest(url):
    if not https_url(url):
        raise ValueError("更新地址无效。")
    request = Request(url, headers={"User-Agent": "SpeakingAudioMaker-Update", "Accept": "application/json"})
    deadline = time.monotonic() + _TOTAL_TIMEOUT_SECONDS
    chunks = bytearray()
    with _https_opener().open(request, timeout=6) as response:
        while len(chunks) <= _MANIFEST_LIMIT:
            if time.monotonic() > deadline:
                raise TimeoutError("获取更新清单超时。")
            block = response.read(min(32768, _MANIFEST_LIMIT + 1 - len(chunks)))
            if not block:
                break
            chunks.extend(block)
    if len(chunks) > _MANIFEST_LIMIT:
        raise ValueError("版本清单过大。")
    return json.loads(chunks.decode("utf-8"), object_pairs_hook=_unique_object)


class UpdateManager:
    def __init__(self, root: Path, config: dict, version: str, fetcher=fetch_manifest):
        self.path = Path(root) / "update-preferences.json"
        self.config = dict(config) if isinstance(config, dict) else {}
        self.version, self.fetcher = version, fetcher
        self.lock = threading.RLock()
        try:
            self.saved = read_json(self.path)
        except (OSError, ValueError):
            self.saved = {}
        if not isinstance(self.saved, dict):
            self.saved = {}
        if type(self.saved.get("automatic")) is not bool:
            self.saved["automatic"] = True
        stamp = self.saved.get("last_attempt_epoch", 0)
        if (type(stamp) not in {int, float} or stamp < 0 or stamp > time.time()
                or not math.isfinite(stamp)):
            self.saved["last_attempt_epoch"] = 0
            self.saved.pop("last_attempt", None)
        self.state = "idle" if self.configured else "unavailable"
        self.message = "可手动检查新版本。" if self.configured else "下载网站尚未上线，暂不联网检查更新。"
        self.available = None
        self.thread = None

    @property
    def configured(self):
        trusted = self.config.get("trusted_keys")
        if not (https_url(self.config.get("manifest_url")) and
                https_url(self.config.get("download_page")) and bool(trusted)):
            return False
        try:
            _keys(trusted)
            Version(self.version)
            return True
        except (ValueError, InvalidVersion):
            return False

    def status(self):
        with self.lock:
            return {"configured": bool(self.configured), "automatic": self.saved.get("automatic", True),
                    "state": self.state, "message": self.message, "current_version": self.version,
                    "channel": self.config.get("channel", "stable"), "last_attempt": self.saved.get("last_attempt"),
                    "available": self.available,
                    "download_page": self.config.get("download_page") if self.configured else None}

    def set_automatic(self, enabled: bool):
        if type(enabled) is not bool:
            raise ValueError("请选择是否自动检查更新。")
        with self.lock:
            self.saved["automatic"] = enabled
            atomic_json(self.path, self.saved)
        return self.status()

    def startup(self):
        with self.lock:
            if not self.configured or not self.saved.get("automatic", True):
                return
            if time.time() - self.saved.get("last_attempt_epoch", 0) < 86400:
                return
            if self.thread and self.thread.is_alive():
                return
            self.thread = threading.Thread(target=self.check, name="public-release-check", daemon=True)
            self.thread.start()

    def validate(self, document):
        payload = verify_signed_document(document, self.config["trusted_keys"], expected_purpose="release")
        channel = self.config.get("channel", "stable")
        raw_version = payload.get("version")
        if not isinstance(raw_version, str):
            raise ValueError("版本号格式无效。")
        version = Version(raw_version)
        if (version.epoch != 0 or version.major != MAJOR or version.is_postrelease
                or version.local is not None or payload.get("channel") != channel):
            raise ValueError("更新不适用于当前版本权益或更新渠道。")
        if channel == "stable" and (version.is_prerelease or version.is_devrelease):
            raise ValueError("普通更新渠道不能推荐候选版本。")
        date = payload.get("published_at")
        if not isinstance(date, str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", date):
            raise ValueError("发布日期格式无效。")
        datetime.fromisoformat(date.replace("Z", "+00:00"))
        notes = payload.get("notes", "")
        if not isinstance(notes, str) or len(notes) > 20000:
            raise ValueError("更新说明格式无效。")
        installer = payload.get("installer", {})
        if (not isinstance(installer, dict) or not https_url(installer.get("url")) or
                not re.fullmatch(r"[0-9a-f]{64}", str(installer.get("sha256", ""))) or
                type(installer.get("size")) is not int or installer["size"] <= 0):
            raise ValueError("安装包校验信息不完整。")
        safe_installer = {"url": installer["url"], "sha256": installer["sha256"], "size": installer["size"]}
        return {"version": str(version), "published_at": date, "notes": notes,
                "installer": safe_installer, "download_page": self.config["download_page"]}

    def check(self):
        with self.lock:
            if not self.configured or self.state == "checking":
                return self.status()
            self.state, self.message = "checking", "正在检查新版本…"
            self.saved.update(last_attempt_epoch=time.time(), last_attempt=datetime.now(timezone.utc).isoformat())
            try:
                atomic_json(self.path, self.saved)
            except OSError:
                self.state, self.message = "error", "无法保存更新检查设置；不影响录音功能。"
                return self.status()
        try:
            release = self.validate(self.fetcher(self.config["manifest_url"]))
            with self.lock:
                self.available = release if Version(release["version"]) > Version(self.version) else None
                self.state = "available" if self.available else "current"
                self.message = "有新版本，可打开下载页查看。" if self.available else "当前没有适用的更新。"
        except Exception as exc:
            logging.getLogger(__name__).warning("Public release check failed (%s)", type(exc).__name__)
            with self.lock:
                self.available = None
                self.state, self.message = "error", "暂时无法获取或验证更新，请稍后重试。不影响本机使用。"
        return self.status()
