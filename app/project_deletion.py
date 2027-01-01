"""Delete only app-owned project trees, with durable, retryable cleanup."""
from __future__ import annotations

import os
import logging
from pathlib import Path
import re
import threading
import time

from .paths import atomic_json, clear_readonly, io_path, is_reparse, read_json, remove_file_retry, rmdir_retry
from .store import now


def linked(path):
    try:
        return is_reparse(path)
    except FileNotFoundError:
        return False


class ProjectDeletion:
    def __init__(self, store, lock):
        self.store, self.lock = store, lock
        self.root = store.root.parent / "project-deletions"
        self.active = False
        self.thread = None
        self.stop = threading.Event()

    @staticmethod
    def valid_id(project_id):
        if not isinstance(project_id, str) or not re.fullmatch(r"[a-f0-9]{32}", project_id):
            raise KeyError("项目不存在。")

    def _root(self):
        if linked(self.root) or self.root.resolve() != self.root.absolute():
            raise ValueError("待清理目录含外部链接，已停止删除。")
        self.root.mkdir(exist_ok=True)
        return self.root

    @staticmethod
    def _check_tree(directory, parent):
        if (linked(parent) or linked(directory) or directory.parent != parent
                or directory.resolve() != directory.absolute()):
            raise ValueError("项目目录含外部链接或路径异常，未删除项目。")
        if not directory.exists():
            return
        def failed(error):
            raise error
        for current, dirs, files in os.walk(io_path(directory), followlinks=False, onerror=failed):
            logical_current = Path(current[4:]) if current.startswith("\\\\?\\") else Path(current)
            for name in [*dirs, *files]:
                path = logical_current / name
                if linked(path):
                    raise ValueError("项目包含符号链接或目录联接，已停止删除。")

    def pending(self):
        if (not self.root.exists() or linked(self.root)
                or self.root.resolve() != self.root.absolute()):
            return []
        rows = []
        for path in sorted(self.root.glob("*.json")):
            if not re.fullmatch(r"[a-f0-9]{32}\.json", path.name) or is_reparse(path):
                continue
            try:
                value = read_json(path)
                if value.get("id") != path.stem or value.get("schema") != 1:
                    continue
                rows.append({key: value.get(key) for key in
                             ("id", "name", "item_count", "status", "message")})
            except (OSError, ValueError, AttributeError):
                continue
        return rows

    def resume(self):
        """Recover staged trees only; never delete a source after a failed move."""
        with self.lock, self.store.lock:
            if self.active or self.stop.is_set():
                return
            rows = self.pending()
            for row in rows:
                staged = self.root / row["id"]
                source = self.store.directory(row["id"])
                if row["status"] == "preparing" and source.exists() and not staged.exists():
                    try:
                        (self.root / (row["id"] + ".json")).unlink(missing_ok=True)
                    except OSError:
                        logging.getLogger(__name__).warning("Unable to remove stale preparing manifest for %s", row["id"])
            if self.pending():
                self._start()

    def delete(self, project_id):
        self.valid_id(project_id)
        root = self._root()
        source = self.store.directory(project_id)
        staged, manifest = root / project_id, root / (project_id + ".json")
        if linked(manifest):
            raise ValueError("项目清理记录含外部链接，已停止删除。")
        if manifest.exists():
            value = read_json(manifest)
            if value.get("id") != project_id or value.get("schema") != 1 or source.exists():
                raise ValueError("项目清理记录冲突，未删除任何新项目。")
            self._check_tree(staged, root)
        else:
            self._check_tree(source, self.store.root)
            project = self.store.load(project_id)
            if project.get("job", {}).get("status") in {
                    "queued", "benchmarking", "loading", "running", "cancelling", "exporting"}:
                raise ValueError("项目任务尚未结束，请完成或取消后再删除。")
            if staged.exists():
                raise ValueError("待清理目录中已有同编号文件，未删除项目。")
            value = {"schema": 1, "id": project_id, "name": project["name"],
                     "item_count": len(project["items"]), "status": "preparing", "created_at": now()}
            atomic_json(manifest, value)
            try:
                deadline = time.monotonic() + 2.0
                delay = .02
                use_extended = os.name == "nt" and (len(str(source)) >= 240 or len(str(staged)) >= 240)
                src_rename = io_path(source) if use_extended else source
                dst_rename = io_path(staged) if use_extended else staged
                while True:
                    try:
                        src_rename.rename(dst_rename)
                        break
                    except OSError as exc:
                        if (os.name != "nt" or getattr(exc, "winerror", None) not in {5, 32, 33}
                                or time.monotonic() >= deadline):
                            raise
                        time.sleep(delay)
                        delay = min(delay * 1.7, .2)
            except OSError as exc:
                try:
                    manifest.unlink(missing_ok=True)
                except OSError:
                    pass
                raise ValueError("项目文件仍被占用或无法移动，项目保持原状，请停止播放后重试。") from exc
        value.update(status="deleting", message="项目已移出工作台，正在清理内部录音和缓存。")
        try:
            atomic_json(manifest, value)
        except OSError:
            # The durable 'preparing' record already exists. After rename the
            # project really is staged: don't misreport that it stayed put.
            logging.getLogger(__name__).exception("Unable to update staged project cleanup status")
        self._start()
        return {"deleted": True, "cleanup_pending": True, "project_id": project_id}

    def _start(self):
        if self.active or self.stop.is_set():
            return
        self.active = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        try:
            self.thread.start()
        except Exception:
            self.active = False
            raise

    def _remove_tree(self, directory):
        self._check_tree(directory, self.root)
        if not directory.exists():
            return
        def failed(error):
            raise error
        for current, dirs, files in os.walk(io_path(directory), topdown=False, followlinks=False, onerror=failed):
            for name in [*files, *dirs]:
                if self.stop.is_set():
                    raise InterruptedError()
                path = Path(current) / name
                if is_reparse(path):
                    raise ValueError("检测到链接或越界路径，清理已停止。")
                clear_readonly(path)
                if path.is_dir():
                    rmdir_retry(path)
                else:
                    remove_file_retry(path, missing_ok=False)
        if self.stop.is_set():
            raise InterruptedError()
        rmdir_retry(directory)

    def _run(self):
        try:
            for row in self.pending():
                if self.stop.is_set():
                    break
                project_id = row["id"]
                manifest = self.root / (project_id + ".json")
                value = None
                try:
                    if linked(manifest):
                        raise ValueError("清理记录含外部链接。")
                    value = read_json(manifest)
                    if value.get("schema") != 1 or value.get("id") != project_id:
                        raise ValueError("清理记录不匹配。")
                    if self.store.directory(project_id).exists():
                        raise ValueError("出现同编号项目，清理已停止。")
                    self._remove_tree(self.root / project_id)
                    manifest.unlink()
                except (OSError, ValueError) as exc:
                    if isinstance(value, dict) and not linked(manifest):
                        value.update(status="cleanup_pending", message=(
                            "清理已中断，下次启动或点击重试可继续。" if isinstance(exc, InterruptedError)
                            else "部分文件被占用或路径异常，清理未完成；停止播放后可重试。"))
                        try:
                            atomic_json(manifest, value)
                        except OSError:
                            logging.getLogger(__name__).exception("Unable to update project cleanup status")
        finally:
            with self.lock:
                self.active = False

    def close(self):
        self.stop.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
