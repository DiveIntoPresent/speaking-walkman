"""Inventory installed runtime dependencies and preserve redistribution notices.

This records evidence, not a legal clearance. Native corresponding-source gaps
remain explicit even when upstream source archives are available.
"""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
import hashlib
from importlib import metadata
import json
from pathlib import Path
import re
import shutil
import sys
import urllib.request

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOTS = ("kokoro-onnx", "onnxruntime", "numpy", "fastapi", "pydantic",
                 "uvicorn", "soundfile", "av", "mutagen", "psutil", "pystray", "Pillow",
                 "setuptools", "pywebview", "cryptography", "packaging")
EXCLUDED = {"sympy", "mpmath"}  # ONNX offline inference does not use symbolic tooling.
SUPPLEMENTAL = {
    "GPL-3.0.txt": "https://www.gnu.org/licenses/gpl-3.0.txt",
    "LGPL-3.0.txt": "https://www.gnu.org/licenses/lgpl-3.0.txt",
    "LGPL-2.1.txt": "https://www.gnu.org/licenses/old-licenses/lgpl-2.1.txt",
    "espeakng-loader-LICENSE.txt": "https://raw.githubusercontent.com/thewh1teagle/espeakng-loader/main/LICENSE",
    "eSpeak-NG-COPYING.txt": "https://raw.githubusercontent.com/espeak-ng/espeak-ng/1.52.0/COPYING",
    "eSpeak-NG-COPYING.APACHE.txt": "https://raw.githubusercontent.com/espeak-ng/espeak-ng/1.52.0/COPYING.APACHE",
    "eSpeak-NG-COPYING.BSD2.txt": "https://raw.githubusercontent.com/espeak-ng/espeak-ng/1.52.0/COPYING.BSD2",
    "eSpeak-NG-COPYING.UCD.txt": "https://raw.githubusercontent.com/espeak-ng/espeak-ng/1.52.0/COPYING.UCD",
    "Kokoro-Apache-2.0.txt": "https://www.apache.org/licenses/LICENSE-2.0.txt",
    "flatbuffers-LICENSE.txt": "https://raw.githubusercontent.com/google/flatbuffers/v25.12.19/LICENSE",
    "FFmpeg-COPYING.LGPLv3.txt": "https://raw.githubusercontent.com/FFmpeg/FFmpeg/n8.0/COPYING.LGPLv3",
    "FFmpeg-COPYING.GPLv3.txt": "https://raw.githubusercontent.com/FFmpeg/FFmpeg/n8.0/COPYING.GPLv3",
}
UPSTREAM_SOURCES = {
    "eSpeak-NG-1.52.0.tar.gz": "https://codeload.github.com/espeak-ng/espeak-ng/tar.gz/refs/tags/1.52.0",
    "FFmpeg-8.0.tar.gz": "https://codeload.github.com/FFmpeg/FFmpeg/tar.gz/refs/tags/n8.0",
    "pyav-ffmpeg-8.0-2.tar.gz": "https://codeload.github.com/PyAV-Org/pyav-ffmpeg/tar.gz/refs/tags/8.0-2",
    "pystray-0.19.5-upstream.tar.gz": "https://codeload.github.com/moses-palmer/pystray/tar.gz/refs/tags/v0.19.5",
}


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def closure():
    installed = {canonicalize_name(dist.metadata["Name"]) for dist in metadata.distributions()
                 if dist.metadata["Name"]}
    if installed.intersection({"onnxruntime", "onnxruntime-gpu", "onnxruntime-directml"}) != {"onnxruntime"}:
        raise RuntimeError("Use an isolated environment with CPU onnxruntime only")
    pending = list(RUNTIME_ROOTS)
    found, missing = {}, []
    while pending:
        name = canonicalize_name(pending.pop())
        if name in found or name in EXCLUDED:
            continue
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            missing.append(name)
            continue
        found[name] = dist
        for requirement in dist.requires or []:
            req = Requirement(requirement)
            if not req.marker or req.marker.evaluate({"extra": ""}):
                pending.append(req.name)
    if missing:
        raise RuntimeError("Missing runtime distributions: " + ", ".join(sorted(set(missing))))
    return found


def fetch(url: str, target: Path) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        temporary = target.with_name(target.name + ".part")
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "SpeakingAudioMaker/1.0 source-notice collector"})
            with urllib.request.urlopen(request, timeout=90) as source, temporary.open("wb") as out:
                shutil.copyfileobj(source, out, length=1024 * 1024)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    return {"url": url, "filename": target.name, "bytes": target.stat().st_size,
            "sha256": digest(target)}


def native_inventory():
    import av
    import espeakng_loader
    dll_root = Path(av.__file__).resolve().parent.parent / "av.libs"
    ffmpeg = {"library_versions": av.library_versions, "dlls": []}
    if dll_root.is_dir():
        for dll in sorted(dll_root.glob("*.dll")):
            ffmpeg["dlls"].append({"filename": dll.name, "bytes": dll.stat().st_size, "sha256": digest(dll)})
        codec_path = next(dll_root.glob("*avcodec*"), None)
        if codec_path:
            codec = ctypes.CDLL(str(codec_path))
            for function, key in (("avcodec_configuration", "configure"), ("avcodec_license", "reported_license")):
                method = getattr(codec, function)
                method.restype = ctypes.c_char_p
                ffmpeg[key] = method().decode("utf-8", "replace")
    espeak_path = Path(espeakng_loader.get_library_path())
    espeak = {"filename": espeak_path.name, "bytes": espeak_path.stat().st_size, "sha256": digest(espeak_path)}
    lib = ctypes.CDLL(str(espeak_path))
    lib.espeak_Info.restype = ctypes.c_char_p
    espeak["reported_version"] = lib.espeak_Info(None).decode("utf-8", "replace")
    import onnxruntime
    ort_folder = Path(onnxruntime.__file__).resolve().parent
    ort_dlls = [{"filename": p.relative_to(ort_folder).as_posix(), "bytes": p.stat().st_size, "sha256": digest(p)}
                for p in sorted(ort_folder.rglob("*.dll"))]
    return {"ffmpeg": ffmpeg, "espeak_ng": espeak,
            "onnxruntime_cpu": {"version": metadata.version("onnxruntime"),
                                    "providers": onnxruntime.get_available_providers(), "dlls": ort_dlls}}


def collect(output: Path, fetch_notices=False, fetch_sources=False) -> dict:
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    packages = []
    distributions = closure()
    for key, dist in sorted(distributions.items()):
        folder = output / "python" / f"{key}-{dist.version}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "METADATA.txt").write_text(dist.read_text("METADATA") or "", encoding="utf-8")
        copied = []
        for entry in dist.files or []:
            if (entry.suffix.lower() not in {".py", ".pyc"}
                    and re.search(r"(?i)(license|licence|copying|notice|authors)", entry.name)):
                source = Path(dist.locate_file(entry))
                if source.is_file():
                    destination = folder / "files" / str(entry).replace("../", "_parent_/")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
                    copied.append(destination.relative_to(output).as_posix())
        declared = dist.metadata.get("License-Expression") or dist.metadata.get("License") or "see METADATA and license files"
        packages.append({"name": dist.metadata["Name"], "version": dist.version,
                         "license_declared": declared[:1000],
                         "project_urls": dist.metadata.get_all("Project-URL") or [],
                         "license_files": copied, "missing_license_file": not bool(copied)})

    base = Path(sys.base_prefix)
    for source in (base / "LICENSE.txt", base / "LICENSE"):
        if source.is_file():
            shutil.copy2(source, output / "Python-LICENSE.txt")
            break
    for source in (ROOT / "LICENSE", ROOT / "docs" / "third-party-licenses.md"):
        if source.is_file():
            shutil.copy2(source, output / source.name)
    installer_notice = ROOT / "installer" / "NSIS-COPYING.txt"
    if installer_notice.is_file():
        installer_legal = output / "installer-toolchain"
        installer_legal.mkdir(exist_ok=True)
        shutil.copy2(installer_notice, installer_legal / "NSIS-3.12-COPYING.txt")
    # The frozen executable contains PyInstaller's bootloader, even though
    # PyInstaller itself is not an application runtime dependency.
    build_tools = []
    for name in ("pyinstaller", "pyinstaller-hooks-contrib"):
        dist = metadata.distribution(name)
        copied = []
        for entry in dist.files or []:
            if re.search(r"(?i)(license|copying|notice)", entry.name) and entry.suffix not in {".py", ".pyc"}:
                source = Path(dist.locate_file(entry))
                if source.is_file():
                    destination = output / "build-tools" / name / source.name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
                    copied.append(destination.relative_to(output).as_posix())
        build_tools.append({"name": name, "version": dist.version, "license_files": copied})
    model_license = ROOT / "models" / "MODEL_LICENSE"
    if model_license.is_file():
        shutil.copy2(model_license, output / "Kokoro-MODEL-LICENSE.txt")

    fetched, failures = [], []
    if fetch_notices:
        for filename, url in SUPPLEMENTAL.items():
            try:
                fetched.append(fetch(url, output / "upstream-notices" / filename))
            except Exception as exc:
                failures.append({"filename": filename, "url": url, "error": type(exc).__name__})
    if fetch_sources:
        for filename, url in UPSTREAM_SOURCES.items():
            try:
                fetched.append(fetch(url, output / "upstream-sources" / filename))
            except Exception as exc:
                failures.append({"filename": filename, "url": url, "error": type(exc).__name__})
        # Exact Python sdist archives preserve the package's original build files.
        for name in ("phonemizer", "pystray", "av", "espeakng-loader", "soundfile", "mutagen"):
            dist = distributions.get(canonicalize_name(name))
            if dist is None:
                continue
            try:
                request = urllib.request.Request(f"https://pypi.org/pypi/{name}/{dist.version}/json")
                with urllib.request.urlopen(request, timeout=60) as response:
                    data = json.load(response)
                source = next((row for row in data["urls"] if row["packagetype"] == "sdist"), None)
                if source is None:
                    # Preserve exact installed Python sources when PyPI only
                    # publishes wheels. This does not settle DLL provenance.
                    folder = output / "upstream-sources" / f"{name}-{dist.version}-installed-python"
                    folder.mkdir(parents=True, exist_ok=True)
                    copied = []
                    for entry in dist.files or []:
                        if entry.suffix == ".py":
                            installed = Path(dist.locate_file(entry))
                            target = folder / str(entry).replace("../", "_parent_/")
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(installed, target)
                            copied.append({"filename": str(entry), "sha256": digest(target)})
                    (folder / "provenance.json").write_text(json.dumps({"package": name, "version": dist.version,
                        "origin": "installed wheel's unmodified Python sources", "files": copied,
                        "native_sources": "See eSpeak NG archive; exact binary build verification remains pending."},
                        ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    fetched.append({"package": name, "version": dist.version,
                                    "installed_python_sources": folder.name, "source_file_count": len(copied)})
                    continue
                row = fetch(source["url"], output / "upstream-sources" / source["filename"])
                if row["sha256"] != source["digests"]["sha256"]:
                    raise ValueError("Source archive hash differs from PyPI metadata")
                fetched.append(row)
            except Exception as exc:
                failures.append({"package": name, "error": type(exc).__name__})

    report = {"generated_utc": datetime.now(timezone.utc).isoformat(),
              "status": "inventory_complete_source_verification_pending",
              "packages": packages, "build_tools": build_tools,
              "excluded_optional_distributions": sorted(EXCLUDED),
              "distribution_substitutions": {},
              "native": native_inventory(), "downloaded_materials": fetched,
              "download_failures": failures,
              "remaining_obligations": [
                  "Match all redistributed native DLLs to exact corresponding sources, patches, compiler and build recipes; upstream version archives alone are not proof of an exact match.",
                  "Verify every FFmpeg external library (including bundled x264/x265, LAME and other DLLs) and supply its notices and corresponding-source materials where required.",
                  "Verify espeakng-loader wheel's DLL/data build against eSpeak NG 1.52.0 source and included loader build recipe.",
                  "Verify libsndfile and its bundled codec dependencies against the soundfile wheel's build recipe and sources.",
                  "Distribute the application's corresponding source ZIP and dependency source materials alongside binary downloads; do not describe this inventory as a completed commercial license audit."]}
    (output / "inventory.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts" / "licenses")
    parser.add_argument("--fetch-notices", action="store_true")
    parser.add_argument("--fetch-sources", action="store_true")
    args = parser.parse_args()
    report = collect(args.output, args.fetch_notices, args.fetch_sources)
    print(json.dumps({"packages": len(report["packages"]), "status": report["status"],
                      "download_failures": report["download_failures"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
