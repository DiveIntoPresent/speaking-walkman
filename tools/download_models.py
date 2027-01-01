"""Download public model resources only; never sends user text or recordings."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
ASSETS = {
    "int8_92": ("kokoro-int8-92.onnx", "https://huggingface.co/onnx-community/Kokoro-82M-v1.0-ONNX/resolve/main/onnx/model_quantized.onnx"),
    "int8_114": ("kokoro-int8-114.onnx", "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.int8.onnx"),
    "fp32": ("kokoro-fp32.onnx", "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.onnx"),
    "voices": ("voices-v1.0.bin", "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/voices-v1.0.bin"),
    "config_92": ("config-92.json", "https://huggingface.co/hexgrad/Kokoro-82M/resolve/main/config.json"),
    "license": ("MODEL_LICENSE", "https://www.apache.org/licenses/LICENSE-2.0.txt"),
}


def sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", choices=ASSETS)
    args = parser.parse_args()
    dest = ROOT / "models"
    dest.mkdir(exist_ok=True)
    report_path = dest / "downloads.json"
    report = json.loads(report_path.read_text("utf-8")) if report_path.exists() else {}
    for key in args.only or ASSETS:
        filename, url = ASSETS[key]
        path = dest / filename
        if path.exists() and key in report and sha(path) == report[key]["sha256"]:
            print(json.dumps({"asset": key, "status": "cached", "bytes": path.stat().st_size}), flush=True)
            continue
        started = time.perf_counter()
        temp = path.with_suffix(path.suffix + ".part")
        request = urllib.request.Request(url, headers={"User-Agent": "SpeakingAudioMaker/1.0 model setup"})
        try:
            with urllib.request.urlopen(request, timeout=90) as response, temp.open("wb") as out:
                expected = response.headers.get("Content-Length")
                for chunk in iter(lambda: response.read(1024 * 1024), b""):
                    out.write(chunk)
            if expected and temp.stat().st_size != int(expected):
                raise ValueError("Incomplete model download")
            if temp.stat().st_size < 100:
                raise ValueError("Unexpectedly small model resource")
            temp.replace(path)
            report[key] = {"filename": filename, "url": url, "bytes": path.stat().st_size,
                           "sha256": sha(path), "download_seconds": round(time.perf_counter() - started, 3)}
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
            print(json.dumps({"asset": key, "status": "downloaded", **report[key]}), flush=True)
        except Exception as exc:
            print(json.dumps({"asset": key, "status": "failed", "error": str(exc)}), flush=True)
            raise


if __name__ == "__main__":
    main()
