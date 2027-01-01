"""Create a fresh Windows build environment with one ONNX Runtime distribution.

Use the complete CPU-only lock without dependency resolution, then install only
the separate development tools. Do not mix CPU, DirectML and CUDA wheels.
Never run this against an existing environment or a user's running release.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
import venv

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venv", type=Path, default=ROOT / ".venv-cpu")
    args = parser.parse_args()
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12):
        raise RuntimeError("Use Windows x64 Python 3.12 to prepare this release")
    destination = args.venv.resolve()
    if destination.exists():
        raise RuntimeError("Choose a new environment directory; existing environments are preserved")
    lock = ROOT / "requirements-lock.txt"
    pins = [line.strip() for line in lock.read_text("utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")]
    ort = [line for line in pins if line.lower().startswith("onnxruntime")]
    if ort != ["onnxruntime==1.24.4"]:
        raise RuntimeError("The lock must include only onnxruntime==1.24.4")
    venv.EnvBuilder(with_pip=True).create(destination)
    python = destination / "Scripts" / "python.exe"
    subprocess.run([str(python), "-m", "pip", "install", "--no-deps", "-r", str(lock)], check=True)
    dev_pins = [line.strip() for line in (ROOT / "requirements-dev.txt").read_text("utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith(("#", "-r"))]
    subprocess.run([str(python), "-m", "pip", "install", *dev_pins], check=True)
    subprocess.run([str(python), "-c", "from tools.build_release import validate_runtime; validate_runtime(); "
                    "import kokoro_onnx, phonemizer, espeakng_loader, fastapi, av, soundfile, mutagen, webview, cryptography; "
                    "print('CPU desktop environment ready; no speech synthesis performed')"], cwd=ROOT, check=True)
    print(f"Prepared: {destination}")
    subprocess.run([str(python), "-m", "pip", "check"], check=True)


if __name__ == "__main__":
    main()
