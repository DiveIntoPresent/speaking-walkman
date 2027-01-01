"""Migration checks private data integrity without speech or external copies."""
from pathlib import Path
import hashlib

import pytest

from app.migration import migrate_legacy, preview_migration
from app.paths import InstanceLock, atomic_json, file_sha, read_json

PID = "a" * 32


def legacy(tmp_path):
    root = tmp_path / "旧便携版" / "data"
    project = root / "projects" / PID
    cache = project / "cache" / "cache123"
    cache.mkdir(parents=True)
    audio = cache / "track.wav"
    audio.write_bytes(b"immutable-waveform")
    record = {"track_path": str(audio), "speech_track_path": str(audio), "audio_sha256": file_sha(audio), "speech_audio_sha256": file_sha(audio)}
    atomic_json(cache / "record.json", record)
    atomic_json(project / "project.json", {"id": PID, "name": "旧录音", "items": [{"id": "q0001"}], "records": {"q0001": record}, "job": {"status": "completed"}, "exports": None})
    (root / "instance.lock").write_bytes(b"1")
    atomic_json(root / "instance.json", {"token": "do-not-copy"})
    atomic_json(root / "license.json", {"license": "do-not-import"})
    return root, project, audio


def test_migration_relocates_paths_validates_audio_and_preserves_original(tmp_path):
    source, project, audio = legacy(tmp_path)
    original = {p.relative_to(source): file_sha(p) for p in source.rglob("*") if p.is_file()}
    destination = tmp_path / "新数据"
    preview = preview_migration(source, destination)
    assert preview["project_count"] == 1 and preview["conflicts"] == []
    result = migrate_legacy(source, destination)
    assert result["status"] == "completed" and result["source_preserved"]
    copied = destination / audio.relative_to(source)
    record = read_json(destination / "projects" / PID / "project.json")["records"]["q0001"]
    assert record["track_path"] == record["speech_track_path"] == str(copied)
    assert file_sha(copied) == file_sha(audio)
    assert not (destination / "instance.json").exists() and not (destination / "license.json").exists()
    assert original == {p.relative_to(source): file_sha(p) for p in source.rglob("*") if p.is_file()}


def test_running_source_rejected_without_copy(tmp_path):
    source, _, _ = legacy(tmp_path)
    with InstanceLock(source / "instance.lock"):
        with pytest.raises(RuntimeError):
            migrate_legacy(source, tmp_path / "new")
    assert not (tmp_path / "new" / "projects").exists()


def test_migration_conflict_never_overwrites_destination(tmp_path):
    source, _, _ = legacy(tmp_path)
    target = tmp_path / "new" / "projects" / PID
    target.mkdir(parents=True)
    marker = target / "important.txt"
    marker.write_text("keep")
    with pytest.raises(ValueError, match="同编号"):
        migrate_legacy(source, tmp_path / "new")
    assert marker.read_text() == "keep"


def test_migration_rejects_external_record_path_and_rolls_back(tmp_path):
    source, project, _ = legacy(tmp_path)
    external = tmp_path / "outside.wav"
    external.write_bytes(b"never-touch")
    p = read_json(project / "project.json")
    p["records"]["q0001"]["track_path"] = str(external)
    atomic_json(project / "project.json", p)
    with pytest.raises(ValueError, match="项目之外"):
        migrate_legacy(source, tmp_path / "new")
    assert external.read_bytes() == b"never-touch"
    assert not (tmp_path / "new" / "projects" / PID).exists()


def test_stale_active_job_is_interrupted_only_in_copy(tmp_path):
    source, project, _ = legacy(tmp_path)
    p = read_json(project / "project.json")
    p["job"]["status"] = "running"
    atomic_json(project / "project.json", p)
    migrate_legacy(source, tmp_path / "new")
    assert read_json(project / "project.json")["job"]["status"] == "running"
    assert read_json(tmp_path / "new" / "projects" / PID / "project.json")["job"]["status"] == "interrupted"


def test_record_hash_failure_never_publishes_partial_project(tmp_path):
    source, _, audio = legacy(tmp_path)
    audio.write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="哈希"):
        migrate_legacy(source, tmp_path / "new")
    assert not (tmp_path / "new" / "projects" / PID).exists()
