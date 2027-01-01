from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import time
import uuid


def resource_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))


def portable_root() -> Path:
    return Path(sys.executable).parent if getattr(sys, "frozen", False) else resource_root()


def default_data_root() -> Path:
    """One stable per-user location, independent of install/update permissions.

    Legacy portable ``data`` is deliberately not silently moved or selected.
    --data-dir remains an explicit developer/test override.
    """
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "SpeakingAudioMaker"


def is_unc_path(value: str | Path) -> bool:
    text = str(value).strip()
    return text.startswith("\\\\") or text.startswith("//")


def io_path(path: Path) -> Path:
    """Use Windows' Unicode extended path form for local disk I/O only.

    Persist ordinary paths in metadata/URLs so portability keeps working without
    requiring a machine-wide Windows LongPathsEnabled registry change.
    """
    path = Path(path)
    if os.name != "nt":
        return path
    value = os.path.abspath(path)
    if value.startswith("\\\\?\\"):
        return Path(value)
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def is_reparse(path: Path) -> bool:
    """Detect symlinks, junctions and mount points without false-positiving on OneDrive/WOF."""
    target = Path(path)
    raw = io_path(target)
    info = raw.lstat()
    if target.is_symlink() or (hasattr(target, "is_junction") and target.is_junction()):
        return True
    if not (getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
        return False
    tag = getattr(info, "st_reparse_tag", 0)
    if tag:
        # Windows IsReparseTagNameSurrogate (bit 29) identifies symlinks,
        # junctions, mount points, and AppExecLinks, while excluding WOF/OneDrive
        # cloud placeholders (IO_REPARSE_TAG_CLOUD* / IO_REPARSE_TAG_WOF).
        return bool(tag & 0x20000000)
    return True


def _is_temporary_windows_lock(exc: OSError) -> bool:
    return os.name == "nt" and (
        isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in {5, 32, 33, 145}
    )


def atomic_replace(source: Path, target: Path, *, timeout: float = 3.0) -> None:
    """Replace target with source, tolerating brief Windows AV/indexer locks."""
    src, dst = io_path(source), io_path(target)
    deadline = time.monotonic() + timeout
    delay = .015
    while True:
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not _is_temporary_windows_lock(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 1.7, .25)


def clear_readonly(path: Path) -> None:
    if os.name == "nt":
        try:
            os.chmod(io_path(path), stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass


def remove_file_retry(path: Path, *, timeout: float = 2.0, missing_ok: bool = True) -> None:
    target = io_path(path)
    deadline = time.monotonic() + timeout
    delay = .02
    while True:
        try:
            target.unlink(missing_ok=missing_ok)
            return
        except OSError as exc:
            clear_readonly(target)
            if not _is_temporary_windows_lock(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 1.7, .2)


def rmdir_retry(path: Path, *, timeout: float = 2.0) -> None:
    target = io_path(path)
    deadline = time.monotonic() + timeout
    delay = .02
    while True:
        try:
            target.rmdir()
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            clear_readonly(target)
            if not _is_temporary_windows_lock(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 1.7, .2)


class InstanceLock:
    """An OS-held byte lock; a stale file is not a running instance."""
    def __init__(self, path: Path, *, create: bool = True):
        self.path, self.create, self.handle = Path(path), create, None

    def acquire(self) -> bool:
        try:
            if not self.create and not self.path.exists():
                return True
            if self.create:
                io_path(self.path.parent).mkdir(parents=True, exist_ok=True)
            self.handle = io_path(self.path).open("a+b" if self.create else "r+b")
        except FileNotFoundError:
            return not self.create
        except OSError:
            self.release()
            return False
        try:
            if os.name == "nt":
                import msvcrt
                if self.create and io_path(self.path).stat().st_size == 0:
                    self.handle.write(b"1")
                    self.handle.flush()
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.release()
            return False

    def release(self):
        if self.handle is not None:
            self.handle.close()
            self.handle = None

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError("软件正在运行，请先退出后再继续。")
        return self

    def __exit__(self, *_):
        self.release()


def atomic_json(path: Path, value) -> None:
    io_path(path.parent).mkdir(parents=True, exist_ok=True)
    # A sibling with a short independent name keeps a valid Windows cache path
    # valid; appending a UUID to record.json can exceed MAX_PATH during migration.
    for _ in range(10):
        temp = path.with_name(uuid.uuid4().hex[:8] + ".tmp")
        try:
            stream = io_path(temp).open("x", encoding="utf-8", newline="\n")
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError("无法创建独立的临时保存文件。")
    try:
        with stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        # Windows antivirus/indexers and readers without FILE_SHARE_DELETE can
        # briefly hold the target. Keep the last good JSON intact while retrying.
        atomic_replace(temp, path, timeout=3.0)
    finally:
        try:
            io_path(temp).unlink(missing_ok=True)
        except OSError:
            pass


def read_json(path: Path):
    return json.loads(io_path(path).read_text(encoding="utf-8-sig"))


def file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with io_path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def content_sha(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def safe_child(base: Path, relative: str) -> Path:
    path = (base / relative).resolve()
    if not path.is_relative_to(base.resolve()) or path == base.resolve():
        raise ValueError("文件路径超出当前项目。")
    return path
