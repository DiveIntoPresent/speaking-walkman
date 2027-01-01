"""Run the real cleanup script in Windows PowerShell 5.1 and a disposable profile."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from contextlib import contextmanager

import pytest


POWERSHELL = shutil.which("powershell.exe")
SCRIPT = Path(__file__).resolve().parents[1] / "installer" / "RemoveOwnedFiles.ps1"
pytestmark = pytest.mark.skipif(os.name != "nt" or not POWERSHELL,
                                reason="Requires Windows PowerShell used by the installer")


def installation(tmp_path, files, relative="Programs/SpeakingAudioMaker"):
    directory = tmp_path / relative
    directory.mkdir(parents=True)
    (directory / "install-files.json").write_text(json.dumps({
        "schema": 1, "product": "SpeakingAudioMaker", "files": files,
    }), encoding="utf-8")
    return directory


def cleanup(tmp_path, directory, *, action=None, new_manifest=None, include_uninstaller=False):
    # Override only the child process's profile. Never inspect or clean the real one.
    assert directory.resolve().is_relative_to(tmp_path.resolve())
    command = [
        POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(SCRIPT), "-InstallDirectory", str(directory),
    ]
    if action:
        command += ["-Action", action]
    if new_manifest:
        assert new_manifest.resolve().is_relative_to(tmp_path.resolve())
        command += ["-NewManifest", str(new_manifest)]
    if include_uninstaller:
        command += ["-IncludeUninstaller"]
    return subprocess.run(command, env={**os.environ, "LOCALAPPDATA": str(tmp_path)},
                          capture_output=True, timeout=30, check=False)


@contextmanager
def exclusive_file(path):
    """Use Windows FILE_SHARE_NONE, including refusal of rename/delete."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        kernel.CloseHandle(handle)


def test_powershell_removes_owned_files_and_preserves_unlisted_content(tmp_path):
    directory = installation(tmp_path, ["SpeakingAudioMaker.exe", "docs/使用说明.txt"])
    (directory / "SpeakingAudioMaker.exe").write_bytes(b"application fixture")
    (directory / "docs").mkdir()
    (directory / "docs" / "使用说明.txt").write_text("fixture", encoding="utf-8")
    (directory / "my-notes.txt").write_text("keep my notes", encoding="utf-8")
    (directory / "recordings").mkdir()
    (directory / "recordings" / "original.mp3").write_bytes(b"keep my recording")
    outside = tmp_path / "personal.txt"
    outside.write_bytes(b"external user content")

    result = cleanup(tmp_path, directory)

    assert result.returncode == 0, result.stdout
    assert not (directory / "SpeakingAudioMaker.exe").exists()
    assert not (directory / "docs").exists()
    assert not (directory / "install-files.json").exists()
    assert (directory / "my-notes.txt").read_text("utf-8") == "keep my notes"
    assert (directory / "recordings" / "original.mp3").read_bytes() == b"keep my recording"
    assert outside.read_bytes() == b"external user content"


@pytest.mark.parametrize("relative", ["../outside.txt", r"..\outside.txt"])
def test_powershell_rejects_escape_before_deleting_any_owned_file(tmp_path, relative):
    directory = installation(tmp_path, ["SpeakingAudioMaker.exe", relative])
    executable = directory / "SpeakingAudioMaker.exe"
    executable.write_bytes(b"keep application")
    outside = directory.parent / "outside.txt"
    outside.write_bytes(b"keep external content")

    result = cleanup(tmp_path, directory)

    assert result.returncode == 23
    assert executable.read_bytes() == b"keep application"
    assert outside.read_bytes() == b"keep external content"
    assert (directory / "install-files.json").is_file()


def test_powershell_refuses_non_application_directory(tmp_path):
    directory = tmp_path / "OtherSoftware"
    directory.mkdir()
    personal = directory / "personal.txt"
    personal.write_bytes(b"keep")

    result = cleanup(tmp_path, directory)

    assert result.returncode == 23
    assert personal.read_bytes() == b"keep"


def update_fixture(tmp_path):
    directory = installation(tmp_path, ["SpeakingAudioMaker.exe", "runtime.dll"])
    (directory / "SpeakingAudioMaker.exe").write_bytes(b"old usable application")
    (directory / "runtime.dll").write_bytes(b"old library")
    (directory / "personal.txt").write_bytes(b"unknown personal content")
    original = {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}
    new_manifest = tmp_path / "new-install-files.json"
    new_manifest.write_text(json.dumps({"schema": 1, "product": "SpeakingAudioMaker",
        "files": ["SpeakingAudioMaker.exe", "new-library.dll"]}), encoding="utf-8")
    return directory, original, new_manifest


@pytest.mark.parametrize("action", ["Remove", "Stage"])
def test_later_locked_file_preserves_all_old_files_before_any_mutation(tmp_path, action):
    directory, original, new_manifest = update_fixture(tmp_path)

    with exclusive_file(directory / "runtime.dll"):
        result = cleanup(tmp_path, directory, action=action,
                         new_manifest=new_manifest if action == "Stage" else None)

    assert result.returncode == 23
    assert {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()} == original
    assert not (directory / ".sam-update-backup").exists()


def write_new_payload(directory, new_manifest):
    (directory / "SpeakingAudioMaker.exe").write_bytes(b"new usable application")
    (directory / "new-library.dll").write_bytes(b"new library")
    (directory / "install-files.json").write_bytes(new_manifest.read_bytes())


@pytest.mark.parametrize("complete_payload", [False, True])
def test_staged_update_rollback_restores_old_bytes_and_preserves_unknown_files(tmp_path, complete_payload):
    directory, original, new_manifest = update_fixture(tmp_path)
    stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
    assert stage.returncode == 0, stage.stdout
    assert (directory / ".sam-update-backup").is_dir()
    assert (directory / "personal.txt").read_bytes() == original["personal.txt"]
    if complete_payload:
        write_new_payload(directory, new_manifest)
    else:
        # Interrupted extraction: the replacement EXE is partial and the new
        # runtime and manifest have not yet been extracted by the installer.
        (directory / "SpeakingAudioMaker.exe").write_bytes(b"partial replacement")

    result = cleanup(tmp_path, directory, action="Rollback")

    assert result.returncode == 0, result.stdout
    assert {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()} == original
    assert not (directory / ".sam-update-backup").exists()
    assert not (directory / "new-library.dll").exists()


def test_committed_update_keeps_new_payload_and_removes_only_old_backup(tmp_path):
    directory, original, new_manifest = update_fixture(tmp_path)
    stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
    assert stage.returncode == 0, stage.stdout
    write_new_payload(directory, new_manifest)

    result = cleanup(tmp_path, directory, action="Commit")

    assert result.returncode == 0, result.stdout
    assert (directory / "SpeakingAudioMaker.exe").read_bytes() == b"new usable application"
    assert (directory / "new-library.dll").read_bytes() == b"new library"
    assert (directory / "install-files.json").read_bytes() == new_manifest.read_bytes()
    assert (directory / "personal.txt").read_bytes() == original["personal.txt"]
    assert not (directory / "runtime.dll").exists()
    assert not (directory / ".sam-update-backup").exists()


def test_new_payload_cannot_overwrite_an_existing_unowned_file(tmp_path):
    directory, original, new_manifest = update_fixture(tmp_path)
    data = json.loads(new_manifest.read_text("utf-8"))
    data["files"].append("personal.txt")
    new_manifest.write_text(json.dumps(data), encoding="utf-8")

    result = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)

    assert result.returncode == 23
    assert {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()} == original
    assert not (directory / ".sam-update-backup").exists()


@pytest.mark.parametrize("finish", ["Commit", "Rollback"])
def test_first_install_transaction_handles_missing_old_directory_and_manifest(tmp_path, finish):
    directory = tmp_path / "Programs" / "SpeakingAudioMaker"
    new_manifest = tmp_path / "new-install-files.json"
    new_manifest.write_text(json.dumps({"schema": 1, "product": "SpeakingAudioMaker",
        "files": ["SpeakingAudioMaker.exe", "new-library.dll"]}), encoding="utf-8")
    assert not directory.exists()

    stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
    assert stage.returncode == 0, stage.stdout
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "personal.txt").write_bytes(b"unlisted content must remain")
    if finish == "Commit":
        write_new_payload(directory, new_manifest)
    else:
        (directory / "SpeakingAudioMaker.exe").write_bytes(b"partial first install")

    result = cleanup(tmp_path, directory, action=finish)

    assert result.returncode == 0, result.stdout
    assert (directory / "personal.txt").read_bytes() == b"unlisted content must remain"
    assert not (directory / ".sam-update-backup").exists()
    if finish == "Commit":
        assert (directory / "SpeakingAudioMaker.exe").read_bytes() == b"new usable application"
        assert (directory / "new-library.dll").read_bytes() == b"new library"
        assert (directory / "install-files.json").read_bytes() == new_manifest.read_bytes()
    else:
        assert not (directory / "SpeakingAudioMaker.exe").exists()
        assert not (directory / "new-library.dll").exists()
        assert not (directory / "install-files.json").exists()


def test_retrying_rollback_after_a_locked_backup_file_preserves_every_old_byte(tmp_path):
    directory, original, new_manifest = update_fixture(tmp_path)
    stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
    assert stage.returncode == 0, stage.stdout
    write_new_payload(directory, new_manifest)
    saved_library = directory / ".sam-update-backup" / "files" / "runtime.dll"

    with exclusive_file(saved_library):
        first = cleanup(tmp_path, directory, action="Rollback")
    assert first.returncode == 23
    assert (directory / ".sam-update-backup").is_dir()

    retry = cleanup(tmp_path, directory, action="Rollback")

    assert retry.returncode == 0, retry.stdout
    assert {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()} == original
    assert not (directory / ".sam-update-backup").exists()


@pytest.mark.parametrize("interrupted_phase", ["staging", "staged"])
def test_stage_retry_recovers_an_interrupted_update_before_starting_a_new_one(tmp_path, interrupted_phase):
    directory, original, new_manifest = update_fixture(tmp_path)
    backup = directory / ".sam-update-backup"
    if interrupted_phase == "staging":
        # Simulate process interruption after moving the first old file, while
        # the old DLL and original install manifest still remain in place.
        (backup / "files").mkdir(parents=True)
        (directory / "SpeakingAudioMaker.exe").rename(backup / "files" / "SpeakingAudioMaker.exe")
        (backup / "state.json").write_text(json.dumps({"schema": 1,
            "product": "SpeakingAudioMaker", "phase": "staging",
            "old": ["SpeakingAudioMaker.exe", "runtime.dll", "install-files.json"],
            "new": ["SpeakingAudioMaker.exe", "new-library.dll", "install-files.json"],
            "new_manifest_required": True}), encoding="utf-8")
    else:
        first = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
        assert first.returncode == 0, first.stdout
        (directory / "SpeakingAudioMaker.exe").write_bytes(b"interrupted extraction")

    retry = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)

    assert retry.returncode == 0, retry.stdout
    for name in ("SpeakingAudioMaker.exe", "runtime.dll", "install-files.json"):
        assert (backup / "files" / name).read_bytes() == original[name]
    assert (directory / "personal.txt").read_bytes() == original["personal.txt"]
    result = cleanup(tmp_path, directory, action="Rollback")
    assert result.returncode == 0, result.stdout
    assert {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()} == original


def test_committed_backup_residue_is_cleaned_without_rolling_back_the_new_program(tmp_path):
    directory, original, new_manifest = update_fixture(tmp_path)
    stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
    assert stage.returncode == 0, stage.stdout
    write_new_payload(directory, new_manifest)
    current = {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}
    backup = directory / ".sam-update-backup"
    with exclusive_file(backup / "files" / "runtime.dll"):
        commit = cleanup(tmp_path, directory, action="Commit")
    assert commit.returncode == 0, commit.stdout
    assert json.loads((backup / "state.json").read_text("utf-8-sig"))["phase"] == "committed"

    # A later upgrade must treat the already committed program as the baseline,
    # never restore the obsolete application from the leftover backup.
    next_stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)

    assert next_stage.returncode == 0, next_stage.stdout
    assert (backup / "files" / "SpeakingAudioMaker.exe").read_bytes() == b"new usable application"
    assert not (backup / "files" / "runtime.dll").exists()
    assert (directory / "personal.txt").read_bytes() == original["personal.txt"]
    result = cleanup(tmp_path, directory, action="Rollback")
    assert result.returncode == 0, result.stdout
    assert {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()} == current


def test_custom_install_folder_with_chinese_spaces_updates_and_removes_owned_files_only(tmp_path):
    directory = installation(tmp_path, ["SpeakingAudioMaker.exe", "runtime.dll"], "软件 空间/口语 安装")
    (directory / "SpeakingAudioMaker.exe").write_bytes(b"old application")
    (directory / "runtime.dll").write_bytes(b"old runtime")
    (directory / "my-notes.txt").write_bytes(b"keep unknown content")
    outside = tmp_path / "external-recording.mp3"
    outside.write_bytes(b"keep outside recording")
    new_manifest = tmp_path / "new-custom-install.json"
    new_manifest.write_text(json.dumps({"schema": 1, "product": "SpeakingAudioMaker",
                                       "files": ["SpeakingAudioMaker.exe", "new-library.dll"]}), "utf-8")

    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    validate = cleanup(tmp_path, directory, action="Validate", new_manifest=new_manifest)
    assert validate.returncode == 0, validate.stdout
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
    assert not (directory / ".sam-update-backup").exists()
    stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
    assert stage.returncode == 0, stage.stdout
    write_new_payload(directory, new_manifest)
    commit = cleanup(tmp_path, directory, action="Commit")
    assert commit.returncode == 0, commit.stdout
    remove = cleanup(tmp_path, directory)
    assert remove.returncode == 0, remove.stdout
    assert [path.name for path in directory.iterdir()] == ["my-notes.txt"]
    assert (directory / "my-notes.txt").read_bytes() == b"keep unknown content"
    assert outside.read_bytes() == b"keep outside recording"


def test_first_custom_install_validation_does_not_create_target(tmp_path):
    directory = tmp_path / "新软件 目录" / "口语工具"
    new_manifest = tmp_path / "new-custom-install.json"
    new_manifest.write_text(json.dumps({"schema": 1, "product": "SpeakingAudioMaker",
                                       "files": ["SpeakingAudioMaker.exe"]}), "utf-8")
    result = cleanup(tmp_path, directory, action="Validate", new_manifest=new_manifest)
    assert result.returncode == 0, result.stdout
    assert not directory.exists()


def test_validation_allows_verified_interrupted_update_without_mutating_backup(tmp_path):
    directory, original, new_manifest = update_fixture(tmp_path)
    stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
    assert stage.returncode == 0, stage.stdout
    write_new_payload(directory, new_manifest)
    backup = directory / ".sam-update-backup"
    before = {path.relative_to(directory).as_posix(): path.read_bytes()
              for path in directory.rglob("*") if path.is_file()}
    validate = cleanup(tmp_path, directory, action="Validate", new_manifest=new_manifest)
    assert validate.returncode == 0, validate.stdout
    after = {path.relative_to(directory).as_posix(): path.read_bytes()
             for path in directory.rglob("*") if path.is_file()}
    assert after == before
    assert (backup / "files" / "SpeakingAudioMaker.exe").read_bytes() == original["SpeakingAudioMaker.exe"]


def test_custom_install_refuses_a_junction_ancestor_without_touching_target(tmp_path):
    real = tmp_path / "actual-target"
    real.mkdir()
    personal = real / "personal.txt"
    personal.write_bytes(b"keep junction target")
    link = tmp_path / "external-link"
    created = subprocess.run([POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
        "New-Item -ItemType Junction -Path $env:SAM_TEST_LINK -Target $env:SAM_TEST_TARGET | Out-Null"],
        env={**os.environ, "SAM_TEST_LINK": str(link), "SAM_TEST_TARGET": str(real)},
        capture_output=True, timeout=30, check=False)
    if created.returncode:
        pytest.skip("This Windows environment does not permit a test junction")
    try:
        result = cleanup(tmp_path, link / "Application", action="Validate")
        assert result.returncode == 23
        assert personal.read_bytes() == b"keep junction target"
        assert not (real / "Application").exists()
    finally:
        # Remove only the verified junction itself; never recurse into its target.
        if link.is_junction():
            link.rmdir()


@pytest.mark.parametrize("action", ["Validate", "Stage"])
def test_unrelated_nonempty_folder_is_refused_even_without_payload_collision(tmp_path, action):
    directory = tmp_path / "OtherSoftware"
    directory.mkdir()
    (directory / "personal.txt").write_bytes(b"never change unrelated files")
    new_manifest = tmp_path / "new-custom-install.json"
    new_manifest.write_text(json.dumps({"schema": 1, "product": "SpeakingAudioMaker",
                                       "files": ["SpeakingAudioMaker.exe"]}), "utf-8")
    result = cleanup(tmp_path, directory, action=action, new_manifest=new_manifest)
    assert result.returncode == 23
    assert [path.name for path in directory.iterdir()] == ["personal.txt"]
    assert (directory / "personal.txt").read_bytes() == b"never change unrelated files"


@pytest.mark.parametrize("relative", [".", "SpeakingAudioMaker", "SpeakingAudioMaker/nested", "Programs"])
def test_install_root_or_user_data_overlap_is_rejected_without_changes(tmp_path, relative):
    directory = tmp_path / relative
    result = cleanup(tmp_path, directory, action="Validate")
    assert result.returncode == 23
    assert not (directory / ".sam-update-backup").exists()


@pytest.mark.parametrize("candidate", ["C:\\", "relative\\folder", r"\\server\share\tool", r"\\?\C:\tool"])
def test_non_local_absolute_or_drive_root_destination_is_rejected_before_traversal(tmp_path, candidate):
    # Validate is explicitly non-mutating. These invalid roots are rejected
    # before any directory listing or path beneath the candidate is inspected.
    result = subprocess.run([POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive",
                             "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
                             "-InstallDirectory", candidate, "-Action", "Validate"],
                            env={**os.environ, "LOCALAPPDATA": str(tmp_path)},
                            capture_output=True, timeout=30, check=False)
    assert result.returncode == 23


def test_installer_directory_choice_reuses_registry_and_keeps_data_separate():
    text = SCRIPT.with_name("SpeakingAudioMaker.nsi").read_text("utf-8-sig")
    assert '!insertmacro MUI_PAGE_DIRECTORY' in text
    assert '!define MUI_PAGE_CUSTOMFUNCTION_LEAVE ValidateInstallDirectory' in text
    assert 'ReadRegStr $RegisteredInstallDir HKCU "${UNINSTALL_KEY}" "InstallLocation"' in text
    assert 'StrCpy $INSTDIR $RegisteredInstallDir' in text
    section = text.split('Section "安装"', 1)[1].split('SectionEnd', 1)[0]
    assert 'Call ValidateInstallDirectory' in section
    assert 'StrCpy $INSTDIR' not in section
    assert section.index('Call ValidateInstallDirectory') < section.index('--prepare-maintenance')
    assert '"InstallLocation" "$INSTDIR"' in section
    assert '!define APP_EXE "SpeakingAudioMakerApp.exe"' in text
    assert '!define UNINSTALL_EXE "UninstallSpeakingAudioMaker.exe"' in text
    assert 'CreateShortcut "$DESKTOP\\口语随身听制作器.lnk" "$INSTDIR\\${APP_EXE}" "" "${APP_ICON}" 0' in section
    assert '"DisplayIcon" "${APP_ICON}"' in section
    assert '"UninstallString" \'$\\"$INSTDIR\\${UNINSTALL_EXE}$\\"\'' in section
    assert 'ReadRegStr $0 HKCU "${UNINSTALL_KEY}" "InstallLocation"' in text
    assert '${If} $INSTDIR != $0' in text


def test_silent_installer_errors_never_wait_for_a_dialog_or_return_success():
    text = SCRIPT.with_name("SpeakingAudioMaker.nsi").read_text("utf-8-sig")
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if "MessageBox MB_OK|MB_ICONSTOP" in line:
            assert line.strip().endswith("/SD IDOK"), line
            assert lines[index + 1].strip() == "SetErrorLevel 23", line
    assert 'StrCpy $DeleteData 0' in text
    confirmation = next(line for line in lines if "MessageBox MB_YESNO" in line)
    assert '/SD IDNO IDYES confirmed' in confirmation
    section = text.split('Section "安装"', 1)[1].split('SectionEnd', 1)[0]
    assert section.index('-Action Recover') < section.index('--prepare-maintenance')
    assert section.index('Call ValidateInstallDirectory') < section.index('-Action Recover')
    assert 'install_done:\n  SetErrorLevel 0' in section.replace('\r\n', '\n')


@pytest.mark.parametrize("phase", ["staging", "staged"])
def test_recover_restores_old_baseline_before_any_executable_can_be_run(tmp_path, phase):
    directory, original, new_manifest = update_fixture(tmp_path)
    stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
    assert stage.returncode == 0, stage.stdout
    state_path = directory / ".sam-update-backup" / "state.json"
    state = json.loads(state_path.read_text("utf-8-sig"))
    state["phase"] = phase
    state_path.write_text(json.dumps(state), "utf-8")
    if phase == "staged":
        # The replacement EXE is present but cannot run without its incomplete
        # runtime. Recover must work before NSIS attempts maintenance on it.
        (directory / "SpeakingAudioMaker.exe").write_bytes(b"incomplete unlaunchable new exe")
    recovered = cleanup(tmp_path, directory, action="Recover")
    assert recovered.returncode == 0, recovered.stdout
    assert {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()} == original
    assert not (directory / ".sam-update-backup").exists()


@pytest.mark.parametrize("phase", ["committed", "restored"])
def test_recover_cleans_finalized_backup_without_overwriting_current_program(tmp_path, phase):
    directory, _, new_manifest = update_fixture(tmp_path)
    stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
    assert stage.returncode == 0, stage.stdout
    write_new_payload(directory, new_manifest)
    current = {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}
    state_path = directory / ".sam-update-backup" / "state.json"
    state = json.loads(state_path.read_text("utf-8-sig"))
    state["phase"] = phase
    state_path.write_text(json.dumps(state), "utf-8")
    recovered = cleanup(tmp_path, directory, action="Recover")
    assert recovered.returncode == 0, recovered.stdout
    assert {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()} == current
    assert not (directory / ".sam-update-backup").exists()


def test_recover_with_a_locked_partial_payload_keeps_every_backup_byte(tmp_path):
    directory, _, new_manifest = update_fixture(tmp_path)
    stage = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest)
    assert stage.returncode == 0, stage.stdout
    write_new_payload(directory, new_manifest)
    before = {path.relative_to(directory).as_posix(): path.read_bytes()
              for path in directory.rglob("*") if path.is_file()}
    with exclusive_file(directory / "SpeakingAudioMaker.exe"):
        recovered = cleanup(tmp_path, directory, action="Recover")
    assert recovered.returncode == 23
    assert {path.relative_to(directory).as_posix(): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("old_uninstallers", [
    ("Uninstall.exe",), ("UninstallSpeakingAudioMaker.exe",),
    ("Uninstall.exe", "UninstallSpeakingAudioMaker.exe"),
])
@pytest.mark.parametrize("finish", ["Commit", "Rollback"])
def test_fixed_executable_name_upgrade_preserves_transaction_and_user_files(tmp_path, old_uninstallers, finish):
    """A name transition removes the legacy entry only after successful commit."""
    directory = installation(tmp_path, ["SpeakingAudioMaker.exe", "runtime.dll"])
    (directory / "SpeakingAudioMaker.exe").write_bytes(b"legacy executable")
    (directory / "runtime.dll").write_bytes(b"old runtime")
    for name in old_uninstallers:
        (directory / name).write_bytes(("old " + name).encode())
    (directory / "user-notes.txt").write_bytes(b"do not touch notes")
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    new_manifest = tmp_path / "renamed-install-files.json"
    new_manifest.write_text(json.dumps({"schema": 1, "product": "SpeakingAudioMaker",
        "files": ["SpeakingAudioMakerApp.exe", "runtime.dll"]}), "utf-8")

    validate = cleanup(tmp_path, directory, action="Validate", new_manifest=new_manifest)
    assert validate.returncode == 0, validate.stdout
    staged = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest, include_uninstaller=True)
    assert staged.returncode == 0, staged.stdout
    state = json.loads((directory / ".sam-update-backup" / "state.json").read_text("utf-8-sig"))
    assert set(old_uninstallers).issubset(state["old"])
    assert "UninstallSpeakingAudioMaker.exe" in state["new"]
    assert "Uninstall.exe" not in state["new"]
    (directory / "SpeakingAudioMakerApp.exe").write_bytes(b"new executable")
    (directory / "runtime.dll").write_bytes(b"new runtime")
    (directory / "UninstallSpeakingAudioMaker.exe").write_bytes(b"new uninstaller")
    (directory / "install-files.json").write_bytes(new_manifest.read_bytes())

    result = cleanup(tmp_path, directory, action=finish)
    assert result.returncode == 0, result.stdout
    assert (directory / "user-notes.txt").read_bytes() == b"do not touch notes"
    assert not (directory / ".sam-update-backup").exists()
    if finish == "Rollback":
        assert {p.name: p.read_bytes() for p in directory.iterdir()} == before
        assert not (directory / "SpeakingAudioMakerApp.exe").exists()
    else:
        assert not (directory / "SpeakingAudioMaker.exe").exists()
        assert not (directory / "Uninstall.exe").exists()
        assert (directory / "SpeakingAudioMakerApp.exe").read_bytes() == b"new executable"
        assert (directory / "UninstallSpeakingAudioMaker.exe").read_bytes() == b"new uninstaller"
        removed = cleanup(tmp_path, directory)
        assert removed.returncode == 0, removed.stdout
        assert [p.name for p in directory.iterdir()] == ["user-notes.txt"]


def test_missing_new_uninstaller_refuses_commit_and_can_restore_legacy(tmp_path):
    directory, original, new_manifest = update_fixture(tmp_path)
    (directory / "Uninstall.exe").write_bytes(b"original uninstaller")
    original["Uninstall.exe"] = b"original uninstaller"
    staged = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest, include_uninstaller=True)
    assert staged.returncode == 0, staged.stdout
    write_new_payload(directory, new_manifest)
    commit = cleanup(tmp_path, directory, action="Commit")
    assert commit.returncode == 23
    assert (directory / ".sam-update-backup" / "files" / "Uninstall.exe").read_bytes() == original["Uninstall.exe"]
    rollback = cleanup(tmp_path, directory, action="Rollback")
    assert rollback.returncode == 0, rollback.stdout
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == original


@pytest.mark.parametrize("name", ["Uninstall.exe", "UninstallSpeakingAudioMaker.exe"])
def test_locked_known_uninstaller_stops_name_upgrade_before_any_file_moves(tmp_path, name):
    directory, _, new_manifest = update_fixture(tmp_path)
    (directory / name).write_bytes(b"locked uninstall fixture")
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    with exclusive_file(directory / name):
        result = cleanup(tmp_path, directory, action="Stage", new_manifest=new_manifest, include_uninstaller=True)
    assert result.returncode == 23
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before
    assert not (directory / ".sam-update-backup").exists()


def test_shortcut_identity_runs_only_after_commit_and_uses_direct_ico():
    text = SCRIPT.with_name("SpeakingAudioMaker.nsi").read_text("utf-8-sig")
    section = text.split('Section "安装"', 1)[1].split('SectionEnd', 1)[0]
    shortcut_lines = [line for line in section.splitlines() if line.strip().startswith("CreateShortcut")]
    assert len(shortcut_lines) == 3
    assert all('"${APP_ICON}" 0' in line for line in shortcut_lines)
    assert section.index("-Action Commit") < section.index("CreateShortcut") < section.index("--install-shell-identity")
    refresh = section.split("--install-shell-identity", 1)[1].split("Goto install_done", 1)[0]
    assert "DetailPrint" in refresh and "Abort" not in refresh and "RollbackUpdate" not in refresh
    assert section.index("-Action Recover") < section.index("Call FindInstalledExecutable") < section.index("--prepare-maintenance")
