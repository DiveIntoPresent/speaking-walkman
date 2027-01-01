"""Exercise directory validation through a real 32-bit NSIS process.

Set SAM_NSIS_COMPILER to makensis.exe, or put makensis.exe on PATH. The
generated executable only normalizes a path and runs the production helper's
read-only Validate action; it contains no installation or registry operations.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import struct
import subprocess

import pytest


INSTALLER = Path(__file__).resolve().parents[1] / "installer"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Requires Windows NSIS and PowerShell")


def _nsis_string(value: str | Path) -> str:
    """Quote a build-time path; candidate paths travel through the environment."""
    value = str(value)
    assert "\r" not in value and "\n" not in value
    return '"' + value.replace("$", "$$").replace('"', '$\\"') + '"'


@pytest.fixture(scope="module")
def validate_harness(tmp_path_factory):
    configured = os.environ.get("SAM_NSIS_COMPILER")
    compiler = configured or shutil.which("makensis.exe")
    if not compiler or not Path(compiler).is_file():
        pytest.skip("Set SAM_NSIS_COMPILER to an available makensis.exe")
    if not shutil.which("powershell.exe"):
        pytest.skip("Requires the Windows PowerShell used by the installer")
    compiler = Path(compiler).resolve()

    build = tmp_path_factory.mktemp("nsis-validate-harness")
    manifest = build / "next-install-files.json"
    manifest.write_text(json.dumps({
        "schema": 1, "product": "SpeakingAudioMaker",
        "files": ["SpeakingAudioMaker.exe", "runtime/fixture.dll"],
    }), encoding="utf-8")
    executable = build / "validate-only.exe"
    source = build / "validate-only.nsi"
    source.write_text(
        "Unicode true\n"
        '!include "LogicLib.nsh"\n'
        f"!include {_nsis_string(INSTALLER / 'InstallPath.nsh')}\n"
        '!insertmacro SAM_DEFINE_NORMALIZE_INSTALL_PATH ""\n'
        'Name "SpeakingAudioMaker directory validation test"\n'
        f"OutFile {_nsis_string(executable)}\n"
        "RequestExecutionLevel user\n"
        "SilentInstall silent\n"
        "Var Log\n"
        "Var Candidate\n"
        "Var Normalized\n"
        "Function .onInit\n"
        "  InitPluginsDir\n"
        '  SetOutPath "$PLUGINSDIR"\n'
        f"  File /oname=RemoveOwnedFiles.ps1 {_nsis_string(INSTALLER / 'RemoveOwnedFiles.ps1')}\n"
        f"  File /oname=next-install-files.json {_nsis_string(manifest)}\n"
        "FunctionEnd\n"
        'Section "Validate only"\n'
        '  ReadEnvStr $0 "SAM_NSIS_RESULT"\n'
        '  FileOpen $Log "$0" w\n'
        '  ReadEnvStr $Candidate "SAM_NSIS_CANDIDATE"\n'
        '  FileWriteUTF16LE $Log "candidate=$Candidate$\\r$\\n"\n'
        '  Push "$Candidate"\n'
        "  Call NormalizeInstallPath\n"
        "  Pop $Normalized\n"
        "  IfErrors normalize_failed normalized\n"
        "  normalize_failed:\n"
        '    FileWriteUTF16LE $Log "normalize_error=1$\\r$\\nnormalized=$Normalized$\\r$\\n"\n'
        "    Goto finished\n"
        "  normalized:\n"
        '    FileWriteUTF16LE $Log "normalize_error=0$\\r$\\nnormalized=$Normalized$\\r$\\n"\n'
        '    StrCpy $INSTDIR "$Normalized"\n'
        '    nsExec::ExecToStack \'"$SYSDIR\\WindowsPowerShell\\v1.0\\powershell.exe" '
        '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass '
        '-File "$PLUGINSDIR\\RemoveOwnedFiles.ps1" -InstallDirectory "$INSTDIR" '
        '-Action Validate -NewManifest "$PLUGINSDIR\\next-install-files.json"\'\n'
        "    Pop $0\n"
        "    Pop $1\n"
        '    FileWriteUTF16LE $Log "validate_exit=$0$\\r$\\nvalidate_output=$1$\\r$\\n"\n'
        "  finished:\n"
        "  FileClose $Log\n"
        "  SetErrorLevel 0\n"
        "SectionEnd\n",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    # Portable distributions keep Include/Plugins beside makensis.exe, while
    # some distributions place the compiler one directory beneath that root.
    for directory in (Path(compiler).resolve().parent, Path(compiler).resolve().parent.parent):
        if (directory / "Include").is_dir() and (directory / "Plugins").is_dir():
            environment["NSISDIR"] = str(directory)
            break
    compiled = subprocess.run(
        [str(compiler), "/V2", "/INPUTCHARSET", "UTF8", str(source)],
        cwd=build, env=environment, capture_output=True, timeout=60, check=False,
    )
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    binary = executable.read_bytes()
    pe_offset = struct.unpack_from("<I", binary, 0x3C)[0]
    assert binary[pe_offset:pe_offset + 4] == b"PE\x00\x00"
    assert struct.unpack_from("<H", binary, pe_offset + 4)[0] == 0x14C, "Harness must be x86 NSIS"
    return executable


def validate_directory(executable, tmp_path, candidate):
    result_file = tmp_path / "nsis-result.txt"
    process_temp = tmp_path / "process-temp"
    process_temp.mkdir()
    profile = tmp_path / "disposable-profile"
    profile.mkdir()
    result = subprocess.run(
        [str(executable)], cwd=tmp_path,
        env={**os.environ, "LOCALAPPDATA": str(profile),
             "TEMP": str(process_temp), "TMP": str(process_temp),
             "SAM_NSIS_CANDIDATE": candidate, "SAM_NSIS_RESULT": str(result_file)},
        capture_output=True, timeout=30, check=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    text = result_file.read_text(encoding="utf-16-le")
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


@pytest.mark.parametrize("case", [
    "missing-target", "missing-parents", "existing-empty", "chinese-spaces",
    "trailing-slash", "dot-segments",
])
def test_real_nsis_validates_new_local_paths_without_creating_them(validate_harness, tmp_path, case):
    target = tmp_path / "install-parent" / "SpeakingAudioMaker"
    if case == "missing-target":
        target.parent.mkdir()
    elif case == "missing-parents":
        target = tmp_path / "missing-parent" / "nested" / "SpeakingAudioMaker"
    elif case == "existing-empty":
        target.mkdir(parents=True)
    elif case == "chinese-spaces":
        target = tmp_path / "安装 位置" / "口语 工具"
    candidate = str(target)
    if case == "trailing-slash":
        candidate += "\\"
    elif case == "dot-segments":
        candidate = str(tmp_path) + "\\unused\\..\\install-parent\\.\\SpeakingAudioMaker\\"
    existed = target.exists()
    ancestor_existed = target.parent.exists()
    sentinel = tmp_path / "personal-recording.bin"
    sentinel.write_bytes(b"personal fixture content")

    result = validate_directory(validate_harness, tmp_path, candidate)

    assert result["candidate"] == candidate
    assert result["normalize_error"] == "0", result
    assert result["normalized"], result
    assert os.path.normcase(result["normalized"]) == os.path.normcase(str(target)), result
    assert result["validate_exit"] == "0", result
    assert target.exists() == existed
    assert target.parent.exists() == ancestor_existed
    if existed:
        assert list(target.iterdir()) == []
    assert sentinel.read_bytes() == b"personal fixture content"


@pytest.mark.parametrize("candidate", [
    r"relative\SpeakingAudioMaker", r"C:relative\SpeakingAudioMaker",
    r"\\server\share\SpeakingAudioMaker", r"\\?\C:\SpeakingAudioMaker",
    "C:\\", 'C:\\invalid"quoted\\SpeakingAudioMaker',
])
def test_real_nsis_refuses_unsafe_paths_before_any_mutation(validate_harness, tmp_path, candidate):
    sentinel = tmp_path / "personal-recording.bin"
    sentinel.write_bytes(b"keep invalid-path fixture")

    result = validate_directory(validate_harness, tmp_path, candidate)

    assert result["candidate"] == candidate
    assert result["normalize_error"] == "1" or result.get("validate_exit") == "23", result
    if result["normalize_error"] == "1":
        assert result["normalized"] == ""
        assert "validate_exit" not in result
    assert sentinel.read_bytes() == b"keep invalid-path fixture"
    assert not (tmp_path / "relative").exists()


def test_real_nsis_refuses_nonempty_unowned_directory_without_changes(validate_harness, tmp_path):
    target = tmp_path / "unrelated-software"
    target.mkdir()
    original = target / "personal.txt"
    original.write_bytes(b"never change this fixture")

    result = validate_directory(validate_harness, tmp_path, str(target))

    assert result["normalize_error"] == "0", result
    assert result["normalized"] == str(target)
    assert result["validate_exit"] == "23", result
    assert list(target.iterdir()) == [original]
    assert original.read_bytes() == b"never change this fixture"


def test_production_callback_uses_shared_normalization_before_validation():
    source = (INSTALLER / "SpeakingAudioMaker.nsi").read_text("utf-8-sig")
    callback = source.split("Function ValidateInstallDirectory\n", 1)[1].split("FunctionEnd", 1)[0]
    assert '!include "InstallPath.nsh"' in source
    assert '!insertmacro SAM_DEFINE_NORMALIZE_INSTALL_PATH ""' in source
    assert "GetFullPathName " not in callback
    assert callback.index("Call NormalizeInstallPath") < callback.index("nsExec::ExecToStack")


@pytest.fixture(scope="module")
def maintenance_executable_harness(tmp_path_factory):
    """Run the production filename selector, never the selected fake EXEs."""
    compiler = os.environ.get("SAM_NSIS_COMPILER") or shutil.which("makensis.exe")
    if not compiler or not Path(compiler).is_file():
        pytest.skip("Set SAM_NSIS_COMPILER to an available makensis.exe")
    compiler = Path(compiler).resolve()
    production = (INSTALLER / "SpeakingAudioMaker.nsi").read_text("utf-8-sig")
    function = "Function FindInstalledExecutable\n" + production.split("Function FindInstalledExecutable\n", 1)[1].split("FunctionEnd", 1)[0] + "FunctionEnd\n"
    define = next(line for line in production.splitlines() if line.startswith("!define APP_EXE "))
    build = tmp_path_factory.mktemp("nsis-maintenance-filename")
    executable = build / "select-only.exe"
    source = build / "select-only.nsi"
    source.write_text(
        "Unicode true\n" + define + "\n"
        'Name "SpeakingAudioMaker maintenance filename test"\n'
        f"OutFile {_nsis_string(executable)}\n"
        "RequestExecutionLevel user\nSilentInstall silent\nVar InstalledExecutable\nVar Log\n"
        + function +
        'Section "Select only"\n'
        'ReadEnvStr $INSTDIR "SAM_NSIS_CANDIDATE"\n'
        "Call FindInstalledExecutable\n"
        'ReadEnvStr $0 "SAM_NSIS_RESULT"\n'
        'FileOpen $Log "$0" w\n'
        'FileWriteUTF16LE /BOM $Log "$InstalledExecutable"\n'
        "FileClose $Log\nSetErrorLevel 0\nSectionEnd\n", encoding="utf-8")
    environment = os.environ.copy()
    for folder in (compiler.parent, compiler.parent.parent):
        if (folder / "Include").is_dir() and (folder / "Plugins").is_dir():
            environment["NSISDIR"] = str(folder)
            break
    compiled = subprocess.run([str(compiler), "/V2", "/INPUTCHARSET", "UTF8", str(source)],
                              cwd=build, env=environment, capture_output=True, timeout=60, check=False)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    return executable


@pytest.mark.parametrize("names,expected", [
    ((), None), (("SpeakingAudioMaker.exe",), "SpeakingAudioMaker.exe"),
    (("SpeakingAudioMakerApp.exe",), "SpeakingAudioMakerApp.exe"),
    (("SpeakingAudioMaker.exe", "SpeakingAudioMakerApp.exe"), "SpeakingAudioMakerApp.exe"),
])
def test_real_nsis_maintenance_prefers_current_name_and_falls_back_to_legacy(maintenance_executable_harness, tmp_path, names, expected):
    target = tmp_path / "中文 安装目录"
    target.mkdir()
    for name in names:
        (target / name).write_bytes(b"not an executable; filename selector must never launch it")
    result_file = tmp_path / "selected.txt"
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    result = subprocess.run([str(maintenance_executable_harness)], cwd=tmp_path,
        env={**os.environ, "SAM_NSIS_CANDIDATE": str(target), "SAM_NSIS_RESULT": str(result_file)},
        capture_output=True, timeout=30, check=False, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result_file.read_text("utf-16") == (str(target / expected) if expected else "")
    assert {p.name: p.read_bytes() for p in target.iterdir()} == before
