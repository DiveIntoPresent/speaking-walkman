"""Explicit, transactional migration of stopped portable projects; no inference."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
import uuid

from .paths import (InstanceLock, atomic_json, clear_readonly, file_sha, io_path,
                    is_reparse, is_unc_path, read_json, remove_file_retry, rmdir_retry)

ACTIVE = {"queued", "benchmarking", "loading", "running", "cancelling", "exporting"}
PATH_KEYS = {"track_path", "speech_track_path"}


def _rename_project(source: Path, destination: Path):
    """Tolerate short Windows indexer/antivirus directory handles, not conflicts."""
    deadline = time.monotonic() + 3
    while True:
        if destination.exists():
            raise ValueError("迁移期间出现同编号项目，已停止以避免覆盖。")
        try:
            os.rename(io_path(source), io_path(destination))
            return
        except OSError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) not in {5, 32, 33} or time.monotonic() >= deadline:
                raise
            time.sleep(.05)


def _tree_files(root: Path):
    if is_reparse(root):
        raise ValueError("迁移目录不能是符号链接或目录联接。")
    def failed(error):
        raise error
    for current, dirs, files in os.walk(io_path(root), followlinks=False, onerror=failed):
        for name in [*dirs, *files]:
            path = Path(current) / name
            if is_reparse(path):
                raise ValueError("旧数据含符号链接或目录联接，请先单独备份并处理。")
        for name in files:
            yield Path(current) / name


def _source_root(source: Path, destination: Path):
    if is_unc_path(source) or is_unc_path(destination):
        raise ValueError("不支持网络共享路径，请选择本机磁盘上的旧版 data 目录。")
    original = Path(source)
    if original.is_symlink() or not original.is_dir() or is_reparse(original):
        raise ValueError("请选择旧版 data 数据目录。")
    source, destination = original.resolve(), Path(destination).resolve()
    if source == destination or source.is_relative_to(destination) or destination.is_relative_to(source):
        raise ValueError("旧数据与新数据目录必须独立，不能相互包含。")
    if not (source / "projects").is_dir():
        raise ValueError("该目录没有 projects 文件夹，请选择旧版 data 目录。")
    if is_reparse(source / "projects"):
        raise ValueError("旧项目目录不能是目录联接。")
    return source, destination


def _project_dirs(source):
    result = []
    for directory in sorted((source / "projects").iterdir()):
        if not directory.is_dir():
            continue
        if not re.fullmatch(r"[a-f0-9]{32}", directory.name) or not (directory / "project.json").is_file():
            raise ValueError("旧数据包含无法识别的项目目录，未复制任何项目。")
        list(_tree_files(directory))
        value = read_json(directory / "project.json")
        if value.get("id") != directory.name or not isinstance(value.get("items"), list):
            raise ValueError("旧项目编号或结构无效，未复制任何项目。")
        if value.get("job", {}).get("status") in ACTIVE and not (source / "instance.lock").is_file():
            raise ValueError("旧任务仍显示运行中且无法验证实例锁，请先在旧版取消并退出。")
        result.append(directory)
    if not result:
        raise ValueError("旧数据目录没有可迁移的项目。")
    return result


def preview_migration(source: Path, destination: Path) -> dict:
    source, destination = _source_root(source, destination)
    with InstanceLock(source / "instance.lock", create=False):
        dirs = _project_dirs(source)
        projects = []
        for directory in dirs:
            value = read_json(directory / "project.json")
            files = list(_tree_files(directory))
            projects.append({"id": directory.name, "name": value.get("name", "旧项目"),
                             "items": len(value["items"]), "bytes": sum(p.stat().st_size for p in files),
                             "conflict": (destination / "projects" / directory.name).exists()})
        return {"projects": projects, "project_count": len(projects),
                "total_bytes": sum(p["bytes"] for p in projects),
                "conflicts": [p["id"] for p in projects if p["conflict"]],
                "source_preserved": True}


def _relocate(value, source: Path, destination: Path, staged_project: Path, project_id: str):
    if isinstance(value, list):
        return [_relocate(v, source, destination, staged_project, project_id) for v in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in PATH_KEYS and isinstance(item, str) and item:
            if is_unc_path(item):
                raise ValueError("旧录音引用了网络路径；迁移不会访问外部共享目录。")
            old = Path(item).resolve()
            allowed = source / "projects" / project_id / "cache"
            if not old.is_relative_to(allowed):
                raise ValueError("旧录音引用了项目之外的路径；迁移不会访问或改写外部作品。")
            relative = old.relative_to(source / "projects" / project_id)
            staged = staged_project / relative
            if not io_path(staged).is_file():
                raise ValueError("旧录音缓存文件缺失，请在旧版修复或先导出文字。")
            expected = value.get("speech_audio_sha256" if key == "speech_track_path" else "audio_sha256")
            if expected and file_sha(staged) != expected:
                raise ValueError("旧录音哈希不一致，迁移已停止，原文件保持不变。")
            result[key] = str(destination / "projects" / project_id / relative)
        else:
            result[key] = _relocate(item, source, destination, staged_project, project_id)
    return result


def _clear_tree_readonly(root: Path):
    for current, dirs, files in os.walk(io_path(root), followlinks=False):
        clear_readonly(Path(current))
        for name in [*dirs, *files]:
            clear_readonly(Path(current) / name)


def _remove_stage(stage: Path):
    if not io_path(stage).exists():
        return
    _clear_tree_readonly(stage)
    for current, dirs, files in os.walk(io_path(stage), topdown=False, followlinks=False):
        for name in files:
            try:
                remove_file_retry(Path(current) / name, timeout=1.0)
            except OSError:
                pass
        for name in dirs:
            try:
                rmdir_retry(Path(current) / name, timeout=1.0)
            except OSError:
                pass
    try:
        rmdir_retry(stage, timeout=1.0)
    except OSError:
        pass


def _verify_export(project: dict, directory: Path):
    exported = project.get("exports")
    if not exported:
        return
    export_id = exported.get("export_id", "")
    if not re.fullmatch(r"[a-f0-9]{32}", export_id):
        raise ValueError("旧导出编号无效。")
    base = directory / "exports" / export_id
    for relative in exported.get("files", []):
        target = (base / relative).resolve()
        if not target.is_relative_to(base.resolve()) or not io_path(target).is_file():
            raise ValueError("旧导出文件不完整或路径异常，请先在旧版检查。")
    archive = directory / "exports" / (export_id + ".zip")
    if not io_path(archive).is_file():
        raise ValueError("旧导出 ZIP 缺失，请先在旧版检查。")


def migrate_legacy(source: Path, destination: Path) -> dict:
    """Copy verified projects, publish only after all checks; never delete source.

    The caller must prevent new destination jobs while this operation is active.
    No license, instance token, old lock, or hardware calibration is imported.
    """
    source, destination = _source_root(source, destination)
    destination.mkdir(parents=True, exist_ok=True)
    batch = uuid.uuid4().hex
    stage = destination / (".migrate-" + batch[:12])
    published = []
    with InstanceLock(source / "instance.lock", create=False), InstanceLock(destination / "migration.lock"):
        directories = _project_dirs(source)
        if any((destination / "projects" / p.name).exists() for p in directories):
            raise ValueError("新目录中已有同编号项目；为避免覆盖，未迁移。请保留两份数据后核对。")
        required = sum(p.stat().st_size for directory in directories for p in _tree_files(directory))
        if shutil.disk_usage(destination).free < required + 32 * 1024 * 1024:
            raise ValueError("磁盘空间不足，无法保留旧数据并复制迁移。")
        stage.mkdir(parents=True, exist_ok=False)
        try:
            for directory in directories:
                target = stage / directory.name
                shutil.copytree(io_path(directory), io_path(target))
                _clear_tree_readonly(target)
                for original in _tree_files(directory):
                    copy = target / original.relative_to(io_path(directory))
                    if file_sha(original) != file_sha(copy):
                        raise ValueError("迁移复制校验失败，原数据保持不变。")
                for metadata in [target / "project.json", *target.glob("cache/**/record.json")]:
                    value = _relocate(read_json(metadata), source, destination, target, directory.name)
                    if metadata.name == "project.json":
                        if value.get("job", {}).get("status") in ACTIVE:
                            value["job"].update(status="interrupted", message="旧版任务已停止，可在新版继续。")
                        _verify_export(value, target)
                    atomic_json(metadata, value)
            (destination / "projects").mkdir(exist_ok=True)
            for directory in directories:
                final = destination / "projects" / directory.name
                if final.exists():
                    raise ValueError("迁移期间出现同编号项目，已停止以避免覆盖。")
                _rename_project(stage / directory.name, final)
                published.append(final)
            result = {"schema": 1, "batch": batch, "status": "completed", "project_count": len(published),
                      "project_ids": [p.name for p in published], "verified_bytes": required,
                      "source_preserved": True}
            atomic_json(destination / "migrations" / (batch + ".json"), result)
            try:
                stage.rmdir()
            except OSError:
                pass  # Empty staging cleanup must not roll back verified data.
            return result
        except Exception:
            logger = logging.getLogger(__name__)
            for final in reversed(published):
                try:
                    _rename_project(final, stage / final.name)
                except OSError:
                    logger.exception("Migration rollback failed for %s", final.name)
            try:
                _remove_stage(stage)
            except OSError:
                logger.exception("Migration staging cleanup failed for %s", stage.name)
            raise
