"""Make an explicit, reproducible model selection; trim only unused voice arrays."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.paths import atomic_json, file_sha


def main():
    import numpy as np
    parser = argparse.ArgumentParser()
    parser.add_argument("id", choices=("int8_92", "int8_114", "fp32"))
    parser.add_argument("--confirmed", action="store_true")
    args = parser.parse_args()
    directory = ROOT / "models"
    downloads = json.loads((directory / "downloads.json").read_text("utf-8"))
    voices = directory / "voices-american.bin"
    with np.load(directory / downloads["voices"]["filename"]) as source:
        with voices.open("wb") as stream:
            np.savez_compressed(stream, **{name: source[name] for name in ("af_heart", "am_michael")})
        with np.load(voices) as trimmed:
            assert trimmed.files == ["af_heart", "am_michael"]
            for name in trimmed.files:
                assert np.array_equal(source[name], trimmed[name])
    model = downloads[args.id]
    selection = {"id": args.id, "filename": model["filename"], "sha256": model["sha256"],
                 "source_url": model["url"], "voices_filename": voices.name,
                 "voices_sha256": file_sha(voices), "voice_arrays_bit_identical": True,
                 "quality_status": "user_confirmed" if args.confirmed else "pending_user_listening"}
    if args.id == "int8_92":
        selection["vocab_filename"] = downloads["config_92"]["filename"]
    atomic_json(directory / "selected.json", selection)
    print(json.dumps({**selection, "model_bytes": (directory / model["filename"]).stat().st_size,
                      "voices_bytes": voices.stat().st_size}, ensure_ascii=True))


if __name__ == "__main__":
    main()
