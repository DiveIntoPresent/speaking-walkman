import json
import os
import threading
import time

import pytest

from app.paths import atomic_json


@pytest.mark.skipif(os.name != "nt", reason="Windows file-sharing behavior")
def test_atomic_json_waits_for_reader_without_delete_sharing(tmp_path):
    import ctypes
    from ctypes import wintypes
    target = tmp_path / "项目.json"
    atomic_json(target, {"old": True})
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # Read/write sharing allowed; delete/replace sharing intentionally denied.
    handle = kernel.CreateFileW(str(target), 0x80000000, 0x1 | 0x2, None, 3, 0x80, None)
    assert handle not in (None, ctypes.c_void_p(-1).value)
    released = threading.Event()
    def release():
        time.sleep(.18)
        kernel.CloseHandle(handle)
        released.set()
    reader = threading.Thread(target=release)
    reader.start()
    start = time.monotonic()
    atomic_json(target, {"new": True})
    assert time.monotonic() - start >= .15
    reader.join(timeout=2)
    assert released.is_set()
    assert json.loads(target.read_text("utf-8")) == {"new": True}
    assert not list(tmp_path.glob("*.tmp"))


def test_atomic_json_preserves_last_valid_state_when_replace_fails(tmp_path, monkeypatch):
    target = tmp_path / "project.json"
    atomic_json(target, {"old": True})
    def unavailable(*args):
        raise OSError(28, "Disk full")
    monkeypatch.setattr("app.paths.os.replace", unavailable)
    with pytest.raises(OSError):
        atomic_json(target, {"new": True})
    assert json.loads(target.read_text("utf-8")) == {"old": True}
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy MAX_PATH regression")
def test_atomic_json_does_not_lengthen_a_valid_cache_path_by_a_uuid(tmp_path):
    # The old record.json.UUID.tmp name exceeded 260 during migration even
    # though the real metadata path was valid. Use a near-limit directory.
    directory = tmp_path / ("x" * max(1, 224 - len(str(tmp_path))))
    target = directory / "record.json"
    assert 235 <= len(str(target)) <= 245
    atomic_json(target, {"中文": "preserved", "old": True})
    atomic_json(target, {"中文": "preserved", "new": True})
    assert json.loads(target.read_text("utf-8")) == {"中文": "preserved", "new": True}
    assert list(directory.iterdir()) == [target]
