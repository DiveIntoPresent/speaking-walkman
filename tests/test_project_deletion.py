"""App-owned deletion boundaries, durable failures and the real HTTP gates."""
from pathlib import Path
import threading

from fastapi.testclient import TestClient
import pytest

from app.paths import atomic_json, read_json
from app.project_deletion import ProjectDeletion
from app.server import create_app
from app.store import ProjectStore

TOKEN = "isolated-project-deletion-token-012345"
AUTH = {"X-App-Token": TOKEN}
TEXT = "Part: 1\nQ: Where do you read?\nA: In the library.\n"


def wait(manager):
    if manager.thread:
        manager.thread.join(5)
        assert not manager.thread.is_alive()
    assert not manager.active


@pytest.fixture
def deletion(tmp_path):
    store = ProjectStore(tmp_path / "data" / "projects", "trial")
    manager = ProjectDeletion(store, threading.RLock())
    yield store, manager
    manager.close()


def erase(manager, pid):
    with manager.lock, manager.store.lock:
        result = manager.delete(pid)
    wait(manager)
    return result


def test_removes_internal_files_and_never_follows_audio_record_paths(deletion, tmp_path):
    store, manager = deletion
    target, other = store.create("Target", TEXT), store.create("Other", TEXT)
    outside = tmp_path / "downloaded.mp3"
    outside.write_bytes(b"downloaded audio")
    source = tmp_path / "original.txt"
    source.write_text(TEXT)
    license_file = store.root.parent / "license.json"
    license_file.write_text("untouched")
    target["records"] = {"x": {"track_path": str(outside)}}
    store.save(target)
    for child in ("cache/question.wav", "exports/one.mp3", "exports/subtitles.lrc"):
        path = store.directory(target["id"]) / child
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"internal test data")
    result = erase(manager, target["id"])
    assert result["deleted"] and result["cleanup_pending"]
    assert not store.directory(target["id"]).exists()
    assert manager.pending() == []
    assert store.list()[0]["id"] == other["id"]
    assert outside.read_bytes() == b"downloaded audio"
    assert source.read_text() == TEXT and license_file.read_text() == "untouched"


@pytest.mark.parametrize("pid", ["", "..", "a" * 31, "A" * 32, "../" + "a" * 32, "C:\\outside"])
def test_invalid_id_never_becomes_a_filesystem_path(deletion, pid):
    store, manager = deletion
    project = store.create("Keep", TEXT)
    with pytest.raises(KeyError):
        erase(manager, pid)
    assert store.load(project["id"])["name"] == "Keep"


def test_failed_atomic_move_leaves_original_and_all_recordings(deletion, monkeypatch):
    store, manager = deletion
    project = store.create("Locked", TEXT)
    source = store.directory(project["id"])
    original = Path.rename
    def fail(path, target):
        if path == source:
            raise PermissionError("held open")
        return original(path, target)
    monkeypatch.setattr(Path, "rename", fail)
    with pytest.raises(ValueError, match="保持原状"):
        erase(manager, project["id"])
    assert source.is_dir() and store.load(project["id"])["name"] == "Locked"
    assert not manager.pending() and not manager.active


def test_cleanup_failure_is_visible_and_can_be_retried(deletion, monkeypatch):
    store, manager = deletion
    project = store.create("Held audio", TEXT)
    remove = manager._remove_tree
    monkeypatch.setattr(manager, "_remove_tree", lambda _: (_ for _ in ()).throw(PermissionError()))
    erase(manager, project["id"])
    assert store.list() == []
    pending = manager.pending()
    assert len(pending) == 1 and pending[0]["status"] == "cleanup_pending"
    assert "清理未完成" in pending[0]["message"]
    assert (manager.root / project["id"] / "project.json").is_file()
    monkeypatch.setattr(manager, "_remove_tree", remove)
    erase(manager, project["id"])
    assert not manager.pending() and not (manager.root / project["id"]).exists()


def test_restart_resumes_only_staged_project(deletion, monkeypatch):
    store, manager = deletion
    project = store.create("Interrupted", TEXT)
    monkeypatch.setattr(manager, "_remove_tree", lambda _: (_ for _ in ()).throw(InterruptedError()))
    erase(manager, project["id"])
    manager.close()
    restarted = ProjectDeletion(store, threading.RLock())
    try:
        restarted.resume()
        wait(restarted)
        assert not restarted.pending() and store.list() == []
    finally:
        restarted.close()


def test_restart_preparing_before_move_never_deletes_original(deletion):
    store, manager = deletion
    project = store.create("Unmoved", TEXT)
    root = manager._root()
    atomic_json(root / (project["id"] + ".json"), {
        "schema": 1, "id": project["id"], "status": "preparing", "name": "Unmoved"})
    manager.resume()
    wait(manager)
    assert not manager.pending() and store.load(project["id"])["name"] == "Unmoved"


def test_conflicting_new_source_is_never_removed_on_retry(deletion, monkeypatch):
    store, manager = deletion
    project = store.create("Old", TEXT)
    monkeypatch.setattr(manager, "_remove_tree", lambda _: (_ for _ in ()).throw(PermissionError()))
    erase(manager, project["id"])
    store.save(project | {"name": "New source"})
    with pytest.raises(ValueError, match="冲突"):
        erase(manager, project["id"])
    assert store.load(project["id"])["name"] == "New source"


@pytest.mark.parametrize("part", ["project", "cache", "staging", "manifest"])
def test_reparse_points_are_rejected_without_deleting_target(deletion, monkeypatch, part):
    from app import project_deletion
    store, manager = deletion
    project = store.create("Keep linked", TEXT)
    directory = store.directory(project["id"])
    (directory / "cache").mkdir()
    candidates = {"project": directory, "cache": directory / "cache", "staging": manager.root,
                  "manifest": manager.root / (project["id"] + ".json")}
    old = project_deletion.linked
    monkeypatch.setattr(project_deletion, "linked", lambda path: Path(path) == candidates[part] or old(path))
    with pytest.raises(ValueError, match="链接|联接"):
        erase(manager, project["id"])
    assert store.load(project["id"])["name"] == "Keep linked"


def test_real_directory_junction_is_not_traversed(deletion, tmp_path):
    import subprocess
    store, manager = deletion
    project = store.create("Junction", TEXT)
    external = tmp_path / "external"
    external.mkdir()
    (external / "keep.txt").write_text("keep")
    link = store.directory(project["id"]) / "external-link"
    # A junction requires no developer mode. Both resolved paths are isolated.
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(external)], capture_output=True)
    if result.returncode:
        pytest.skip("Windows junction creation unavailable")
    try:
        with pytest.raises(ValueError, match="链接|联接"):
            erase(manager, project["id"])
        assert (external / "keep.txt").read_text() == "keep"
    finally:
        link.rmdir()  # Remove the junction itself; no recursion.


def test_real_windows_open_file_is_preserved_until_unlock_then_retry(deletion):
    import ctypes
    from ctypes import wintypes
    store, manager = deletion
    project = store.create("Actual file lock", TEXT)
    path = store.directory(project["id"]) / "held.wav"
    path.write_bytes(b"isolated audio")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)
    assert handle and handle != ctypes.c_void_p(-1).value
    try:
        try:
            erase(manager, project["id"])
        except ValueError as exc:
            assert "保持原状" in str(exc)
            assert path.read_bytes() == b"isolated audio"
        else:
            assert manager.pending()[0]["status"] == "cleanup_pending"
            assert (manager.root / project["id"] / "held.wav").read_bytes() == b"isolated audio"
    finally:
        kernel.CloseHandle(handle)
    erase(manager, project["id"])
    assert manager.pending() == [] and store.list() == []


@pytest.mark.parametrize("edition", ["trial", "full"])
def test_authenticated_delete_and_busy_gates(tmp_path, monkeypatch, edition):
    app = create_app(tmp_path, token=TOKEN, edition=edition, model_config={"id": "isolated"})
    with TestClient(app) as client:
        service, store = app.state.service, app.state.store
        project = store.create("HTTP test", TEXT)
        url = "/api/projects/" + project["id"]
        assert client.delete(url).status_code == 403
        assert client.delete(url, headers=AUTH | {"Origin": "https://other.example"}).status_code == 403
        service.preview_active = {"id": "isolated-preview"}
        assert client.delete(url, headers=AUTH).status_code == 409
        service.preview_active = None
        service.active = (project["id"], "isolated-job")
        assert client.delete(url, headers=AUTH).status_code == 409
        service.active = None
        entered, release = threading.Event(), threading.Event()
        remove = service.deletions._remove_tree
        def slow(path):
            entered.set()
            assert release.wait(3)
            remove(path)
        monkeypatch.setattr(service.deletions, "_remove_tree", slow)
        try:
            response = client.delete(url, headers=AUTH)
            assert response.status_code == 200, response.text
            assert entered.wait(2)
            state = client.get("/api/projects", headers=AUTH).json()
            assert state["projects"] == [] and state["cleanup_active"]
            assert state["pending_deletions"][0]["id"] == project["id"]
            assert client.delete(url, headers=AUTH).status_code == 409
            assert client.post("/api/projects", headers=AUTH, json={"text": TEXT}).status_code == 409
            assert client.post("/api/migration/import", headers=AUTH, json={"source": str(tmp_path)}).status_code == 409
            assert client.post(url + "/jobs", headers=AUTH, json={}).status_code == 400
        finally:
            release.set()
            wait(service.deletions)
        assert client.get("/api/projects", headers=AUTH).json()["pending_deletions"] == []
        assert client.delete(url, headers=AUTH).status_code == 404
