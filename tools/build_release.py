"""Build the Windows desktop application and optional NSIS installer for open-source releases."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIRS = ("app", "assets", "docs", "tools", "tests", "installer", "website")
SOURCE_FILES = ("launcher.py", "README.md", "requirements.txt", "requirements-dev.txt", "requirements-lock.txt", "pyproject.toml", "LICENSE", ".gitignore", ".gitattributes", "release-config.json")
COLLECT_ALL = ("kokoro_onnx", "phonemizer", "espeakng_loader", "webview", "pythonnet", "clr_loader")
EXCLUDED = ("torch", "torchaudio", "torchvision", "transformers", "faster_whisper",
            "whisper", "pytest", "httpx", "sympy", "mpmath", "tkinter",
            "matplotlib", "IPython", "notebook", "onnxruntime.quantization",
            "onnxruntime.transformers", "onnxruntime.tools", "pypdf", "webview.platforms.cef",
            "webview.platforms.qt", "webview.platforms.gtk", "webview.platforms.cocoa")


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_source(destination: Path, source_root: Path = ROOT):
    destination.mkdir(parents=True, exist_ok=False)
    ignored = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".pytest_cache", ".mypy_cache",
                                    "benchmark_models.py", "*_private.py", "dist", "node_modules",
                                    "*.dpapi", "*.csv", "*.sqlite", "*.sqlite3", "*.db", "*.pem", "*.key")
    for name in SOURCE_DIRS:
        source = source_root / name
        if source.is_dir():
            shutil.copytree(source, destination / name, ignore=ignored)
    for name in SOURCE_FILES:
        source = source_root / name
        if source.is_file():
            shutil.copy2(source, destination / name)
    # Keep the reproducible selection and upstream license in source packages,
    # while excluding downloaded weights and alternative benchmark resources.
    for name in ("selected.json", "MODEL_LICENSE"):
        source = source_root / "models" / name
        if source.is_file():
            (destination / "models").mkdir(exist_ok=True)
            shutil.copy2(source, destination / "models" / name)


def selected_resources():
    selected_path = ROOT / "models" / "selected.json"
    if not selected_path.is_file():
        raise RuntimeError("models/selected.json is required before packaging")
    selected = json.loads(selected_path.read_text("utf-8"))
    references = [("filename", "sha256"), ("voices_filename", "voices_sha256")]
    if selected.get("vocab_filename"):
        references.append(("vocab_filename", "vocab_sha256"))
    resources = []
    for field, hash_field in references:
        filename = selected.get(field)
        if not filename or Path(filename).name != filename or "/" in filename or "\\" in filename:
            raise RuntimeError(f"Invalid model resource reference: {field}")
        path = ROOT / "models" / filename
        if not path.is_file():
            raise RuntimeError(f"Missing model resource: {filename}")
        if selected.get(hash_field) and sha(path) != selected[hash_field]:
            raise RuntimeError(f"Model resource hash differs: {filename}")
        resources.append(path)
    license_path = ROOT / "models" / "MODEL_LICENSE"
    if not license_path.is_file():
        raise RuntimeError("The model's MODEL_LICENSE is required before packaging")
    return selected, [*resources, license_path, selected_path]


def zip_tree(source: Path, target: Path):
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                archive.write(path, (Path(source.name) / path.relative_to(source)).as_posix())


def validate_runtime(*, gpu: bool = False):
    installed = {dist.metadata["Name"].lower().replace("_", "-"): dist.version
                 for dist in metadata.distributions() if dist.metadata["Name"]}
    runtimes = {name for name in installed if name in {"onnxruntime", "onnxruntime-gpu", "onnxruntime-directml"}}
    import onnxruntime
    providers = onnxruntime.get_available_providers()
    if gpu:
        if runtimes != {"onnxruntime-gpu"}:
            raise RuntimeError("GPU build requires an isolated environment with only onnxruntime-gpu installed")
        if "CUDAExecutionProvider" not in providers or "DmlExecutionProvider" in providers:
            raise RuntimeError("The GPU package requires CUDAExecutionProvider without DirectML")
    else:
        if runtimes != {"onnxruntime"} or installed["onnxruntime"] != "1.24.4":
            raise RuntimeError("Build in the isolated CPU environment: only onnxruntime==1.24.4 may be installed")
        if "CPUExecutionProvider" not in providers or "DmlExecutionProvider" in providers:
            raise RuntimeError("The unified CPU package requires the CPU runtime without DirectML")
    if installed.get("pywebview") != "6.2.1":
        raise RuntimeError("The desktop shell requires pywebview==6.2.1")


def validate_release_config():
    path = ROOT / "release-config.json"
    config = json.loads(path.read_text("utf-8"))
    def inspect(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if any(word in key.lower() for word in ("private", "secret", "inventory", "activation_code")):
                    raise ValueError("Private signing material or license inventory cannot enter a release")
                inspect(item)
        elif isinstance(value, list):
            for item in value:
                inspect(item)
        elif isinstance(value, str) and "PRIVATE KEY" in value:
            raise ValueError("Private key detected in release configuration")
    inspect(config)
    if not config.get("updates", {}).get("trusted_keys"):
        raise ValueError("A production update verification public key is required before packaging")
    return path


def build_installer(release: Path, version: str, compiler: Path, *, gpu: bool = False):
    compiler = compiler.resolve()
    if not compiler.is_file() or compiler.name.lower() != "makensis.exe":
        raise ValueError("Select the portable NSIS makensis.exe compiler")
    suffix = "-GPU" if gpu else ""
    output = release.with_name(f"SpeakingAudioMaker-{version}{suffix}-Setup.exe")
    command = [str(compiler), "/V3", "/INPUTCHARSET", "UTF8", f"/DPAYLOAD={release.resolve()}", f"/DVERSION={version}",
               f"/DOUTPUT={output.resolve()}", str(ROOT / "installer" / "SpeakingAudioMaker.nsi")]
    log = output.with_suffix(".build.log")
    with log.open("w", encoding="utf-8") as stream:
        subprocess.run(command, cwd=ROOT / "installer", stdout=stream, stderr=subprocess.STDOUT,
                       check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return {"filename": output.name, "bytes": output.stat().st_size, "sha256": sha(output),
            "code_signed": False, "tested_install_uninstall": False}


def build_edition(edition: str, build_root: Path, licenses: Path, version: str,
                  source_base: Path = ROOT, *, gpu: bool = False) -> dict:
    if edition != "full":
        raise ValueError("Open-source releases build the full edition only")
    validate_runtime(gpu=gpu)
    release_config = validate_release_config()
    selected, resources = selected_resources()
    stage = build_root / edition
    copy_source(stage, source_root=source_base)
    (stage / "app" / "build_info.py").write_text(
        f'"""Generated release constants; no browser-supplied edition overrides."""\nEDITION = {edition!r}\nVERSION = {version!r}\n',
        encoding="utf-8")
    models = stage / "models"
    models.mkdir(exist_ok=True)
    for source in resources:
        shutil.copy2(source, models / source.name)
    legal = stage / "licenses"
    shutil.copytree(licenses, legal, ignore=shutil.ignore_patterns("upstream-sources"))

    # A stable new file identity avoids previously cached generic/Python icons
    # from early candidate releases; the installer migrates the former name.
    application_name = "SpeakingAudioMakerApp"
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--windowed",
               "--name", application_name, "--contents-directory", "_internal",
               "--icon", str(stage / "assets" / "icons" / "speaking-audio-maker.ico"),
               "--paths", str(stage), "--specpath", str(stage / "spec"),
               "--workpath", str(stage / "work"), "--distpath", str(stage / "dist"),
               "--add-data", f"{stage / 'assets'}{os.pathsep}assets",
               "--add-data", f"{models}{os.pathsep}models",
               "--add-data", f"{legal}{os.pathsep}licenses",
               "--add-data", f"{release_config}{os.pathsep}."]
    static = stage / "app" / "static"
    if static.is_dir():
        command.extend(["--add-data", f"{static}{os.pathsep}app/static"])
    for package in COLLECT_ALL:
        command.extend(["--collect-all", package])
    # Built-in hooks already collect NumPy/PyAV/ORT runtime DLLs. Collecting all
    # their package data also copies unused test models, headers and fixtures.
    for package in ("soundfile", "numpy", "onnxruntime", "pystray", "PIL"):
        command.extend(["--collect-binaries", package])
    if gpu:
        for cuda_pkg in ("nvidia.cublas", "nvidia.cuda_runtime", "nvidia.cudnn", "nvidia.cufft", "nvidia.curand", "nvidia.nvjitlink"):
            try:
                __import__(cuda_pkg)
                command.extend(["--collect-binaries", cuda_pkg])
            except ImportError:
                pass
    for package in ("pystray", "PIL"):
        command.extend(["--collect-data", package])
    for package in ("uvicorn.logging", "uvicorn.loops.asyncio", "uvicorn.protocols.http.h11_impl",
                    "uvicorn.lifespan.on", "pystray._win32", "PIL.Image", "PIL.ImageDraw", "webview.platforms.winforms", "webview.platforms.edgechromium"):
        command.extend(["--hidden-import", package])
    for package in ("kokoro-onnx", "phonemizer", "onnxruntime", "soundfile", "av", "mutagen", "pywebview", "cryptography"):
        command.extend(["--copy-metadata", package])
    for module in EXCLUDED:
        command.extend(["--exclude-module", module])
    command.append(str(stage / "launcher.py"))
    started = time.perf_counter()
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONNOUSERSITE"] = "1"
    log_path = stage / "build.log"
    with log_path.open("w", encoding="utf-8") as log:
        outcome = subprocess.run(command, cwd=stage, env=env, stdout=log, stderr=subprocess.STDOUT)
    if outcome.returncode:
        raise RuntimeError(f"PyInstaller {edition} failed; see {log_path.relative_to(ROOT)}")
    application = stage / "dist" / application_name
    forbidden = []
    for path in application.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(application).as_posix().lower()
        if (relative.startswith(("_internal/torch/", "_internal/whisper/", "_internal/faster_whisper/"))
                or path.suffix.lower() in {".pt", ".pth", ".m4a"}
                or (path.suffix.lower() == ".onnx" and relative != "_internal/models/" + selected["filename"].lower())
                or any(value in path.name.lower() for value in (("directml", "onnxruntime_providers_dml") if gpu else ("cudnn", "cudart", "cublas", "directml", "onnxruntime_providers_dml")))):
            forbidden.append(relative)
    if forbidden:
        raise RuntimeError("Unexpected development/model/CUDA resources in frozen package: " + ", ".join(forbidden))
    release_name = f"SpeakingAudioMaker-{version}" + ("-GPU" if gpu else "")
    release = build_root / "release" / release_name
    release.parent.mkdir(exist_ok=True)
    shutil.copytree(application, release)
    shutil.copy2(ROOT / "LICENSE", release / "LICENSE")
    shutil.copy2(ROOT / "README.md", release / "README.md")
    for name in ("使用说明.md", "使用说明.txt"):
        source = ROOT / "docs" / name
        if source.is_file():
            shutil.copy2(source, release / name)
    if (ROOT / "docs" / "user-guide.md").is_file() and not (release / "使用说明.md").exists():
        shutil.copy2(ROOT / "docs" / "user-guide.md", release / "使用说明.md")
    if (ROOT / "assets" / "templates").is_dir():
        shutil.copytree(ROOT / "assets" / "templates", release / "模板")
    if (ROOT / "assets" / "banks").is_dir():
        shutil.copytree(ROOT / "assets" / "banks", release / "免费雅思题库")
    is_rc = "rc" in version.lower()
    edition_line = "版本：免费开源完整版（GPL-3.0）"
    release_line = ("本包为候选发行版。请参阅测试报告、已知限制和 _internal/licenses/inventory.json。" if is_rc
                    else "本包为正式发行版。请参阅使用说明和 _internal/licenses/inventory.json。")
    compute_line = ("完整精度 FP32 模型，支持 NVIDIA CUDA GPU 自动加速（无 N 卡或异常自动回退 CPU），独立软件窗口，无需账号。"
                    if gpu else "完整精度 FP32 模型，本机 CPU 合成，独立软件窗口，无需账号。")
    (release / "发行信息.txt").write_text(
        f"口语随身听制作器 {version}\n{edition_line}\nAI 合成学习音频\n"
        f"{release_line}\n"
        "源代码和依赖源码材料与本运行包一同开源提供。\n"
        f"{compute_line}\n"
        "双击 SpeakingAudioMakerApp.exe 启动；无需安装 Python。\n", encoding="utf-8")
    docs = release / "docs"
    docs.mkdir(exist_ok=True)
    for name in ("user-guide.md", "release-notes.md", "third-party-licenses.md"):
        path = ROOT / "docs" / name
        if path.is_file():
            shutil.copy2(path, docs / name)
    manifest_files = [path.relative_to(release).as_posix() for path in sorted(release.rglob("*")) if path.is_file()]
    (release / "install-files.json").write_text(json.dumps({"schema": 1, "product": "SpeakingAudioMaker",
        "version": version, "files": manifest_files}, ensure_ascii=False, indent=2), encoding="utf-8")
    archive = release.with_name(release.name + ".zip")
    zip_tree(release, archive)
    files = [path for path in release.rglob("*") if path.is_file()]
    return {"edition": edition, "version": version, "folder": release.relative_to(ROOT).as_posix(),
            "zip": archive.relative_to(ROOT).as_posix(), "file_count": len(files),
            "uncompressed_bytes": sum(path.stat().st_size for path in files),
            "zip_bytes": archive.stat().st_size, "zip_sha256": sha(archive),
            "build_seconds": round(time.perf_counter() - started, 3),
            "model": {key: selected.get(key) for key in ("id", "filename", "sha256", "quality_status")},
            "checks": {"forbidden_resources": "passed", "frozen_runtime": "not_yet_tested",
                       "clean_machine": "not_yet_tested", "commercial_license_review": "pending"}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--edition", choices=("full", "unified"), default="full")
    parser.add_argument("--nsis", type=Path, help="Path to a verified portable makensis.exe; never installs build tools")
    parser.add_argument("--licenses", type=Path, default=ROOT / "artifacts" / "licenses")
    parser.add_argument("--prepare-only", action="store_true", help="Validate resources and prepare source ZIP; do not freeze")
    parser.add_argument("--gpu", action="store_true", help="Build the optional NVIDIA CUDA GPU accelerated package (requires onnxruntime-gpu environment)")
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError("Use the project's Python 3.12 virtual environment")
    if not (ROOT / "launcher.py").is_file():
        raise RuntimeError("launcher.py must exist before building")
    info = {}
    exec((ROOT / "app" / "build_info.py").read_text("utf-8"), info)
    version = info["VERSION"]
    build_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    build_root = ROOT / "artifacts" / "build-staging" / build_id
    build_root.mkdir(parents=True)
    selected_resources()
    icons = [ROOT / "assets" / "icons" / f"speaking-audio-maker.{extension}"
             for extension in ("svg", "png", "ico")]
    if any(not path.is_file() for path in icons):
        raise RuntimeError("Missing shared icon assets; run tools/build_icons.py before packaging")
    cover = ROOT / "assets" / "icons" / "speaking-audio-maker-cover.jpg"
    if not cover.is_file():
        raise RuntimeError("Missing verified embedded MP3 cover asset")
    source = build_root / "release" / f"SpeakingAudioMaker-{version}-source"
    copy_source(source)
    inventory_path = args.licenses / "inventory.json"
    inventory = json.loads(inventory_path.read_text("utf-8")) if inventory_path.is_file() else None
    if inventory:
        pins = {row["name"]: row["version"] for row in inventory["packages"] + inventory.get("build_tools", [])}
        (source / "requirements-lock.txt").write_text(
            "# Exact Windows build environment dependency versions; generated from the license inventory.\n" +
            "\n".join(f"{name}=={value}" for name, value in sorted(pins.items(), key=lambda pair: pair[0].lower())) + "\n",
            encoding="utf-8")
    source_zip = source.with_name(source.name + ".zip")
    zip_tree(source, source_zip)
    report = {"build_id": build_id, "version": version,
              "mp3_cover": {"filename": cover.relative_to(ROOT).as_posix(), "sha256": sha(cover),
                            "bytes": cover.stat().st_size},
              "icons": {path.relative_to(ROOT).as_posix(): {"sha256": sha(path), "bytes": path.stat().st_size}
                        for path in icons}, "source_zip": source_zip.relative_to(ROOT).as_posix(),
              "source_zip_bytes": source_zip.stat().st_size, "source_zip_sha256": sha(source_zip),
              "source_files_sha256": {path.relative_to(source).as_posix(): sha(path)
                                      for path in sorted(source.rglob("*")) if path.is_file()}, "packages": []}
    if inventory:
        materials_zip = source.parent / f"SpeakingAudioMaker-{version}-dependency-materials.zip"
        zip_tree(args.licenses, materials_zip)
        report.update({"dependency_materials_zip": materials_zip.relative_to(ROOT).as_posix(),
                       "dependency_materials_zip_bytes": materials_zip.stat().st_size,
                       "dependency_materials_zip_sha256": sha(materials_zip),
                       "license_inventory_status": inventory["status"]})
    if not args.prepare_only:
        if not (args.licenses / "inventory.json").is_file():
            raise RuntimeError("Run tools/collect_licenses.py before building binary packages")
        for edition in ("full",):
            row = build_edition(edition, build_root, args.licenses, version, source_base=source, gpu=args.gpu)
            if args.nsis:
                row["installer"] = build_installer(ROOT / row["folder"], version, args.nsis, gpu=args.gpu)
            report["packages"].append(row)
            print(json.dumps(row, ensure_ascii=False), flush=True)
    (build_root / "build-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"report": (build_root / 'build-report.json').relative_to(ROOT).as_posix(),
                      "source_zip": report["source_zip"]}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
