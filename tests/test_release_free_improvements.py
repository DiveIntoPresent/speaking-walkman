"""Regression tests covering Free Open-Source mode, hardening, speech rules, subtitles, and site/installer upgrades."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest

from app.domain import GenerationSettings, QuestionItem
from app.exporter import _safe_name, _validate
from app.limits import apply_pronunciations, inspect_body
from app.parser import parse_text
from app.paths import atomic_replace, is_unc_path
from app.server import create_app
from app.spoken_text import SPOKEN_TEXT_VERSION, spoken_text
from app.store import ProjectStore
from app.subtitles import build_subtitles
from app.updates import https_url

ROOT = Path(__file__).resolve().parents[1]


def test_free_open_source_distribution_enables_full_edition_and_voice_samples(tmp_path):
    app = create_app(data_dir=tmp_path / "data", token="test-token-1234567890")
    try:
        client = TestClient(app)
        headers = {"X-App-Token": "test-token-1234567890"}
        info = client.get("/api/info", headers=headers)
        assert info.status_code == 200
        body = info.json()
        assert body["edition"] == "full"
        assert body["distribution"]["mode"] == "free_open_source"
        assert body["distribution"]["repository_url"] == "https://github.com/DiveIntoPresent/speaking-walkman"
        assert body["distribution"]["support_url"] is None
        qrs = {q["id"]: q for q in body["distribution"]["tip_qr_codes"]}
        assert qrs["wechat"]["url"] == "/api/support-qr/wechat"
        assert qrs["alipay"]["url"] == "/api/support-qr/alipay"
        for ch in ("wechat", "alipay"):
            qr_resp = client.get(f"/api/support-qr/{ch}", headers=headers)
            assert qr_resp.status_code == 200
            assert qr_resp.headers["content-type"].startswith("image/jpeg")
            assert len(qr_resp.content) > 10_000
        assert client.get("/api/support-qr/other", headers=headers).status_code == 404
        voices = {v["id"]: v for v in body["voices"]}
        assert voices["af_heart"]["sample_url"] == "/api/voice-samples/af_heart"
        assert voices["am_michael"]["sample_url"] == "/api/voice-samples/am_michael"
        assert info.headers.get("x-frame-options") == "DENY"

        for vid in ("af_heart", "am_michael"):
            sample = client.get(f"/api/voice-samples/{vid}", headers=headers)
            assert sample.status_code == 200
            assert sample.headers["content-type"].startswith("audio/mpeg")
            assert len(sample.content) > 10_000

        bad = client.get("/api/voice-samples/unknown_voice", headers=headers)
        assert bad.status_code == 404
    finally:
        app.state.service.close()


def test_explicit_trial_edition_remains_respected_for_paid_reuse(tmp_path):
    app = create_app(data_dir=tmp_path / "data", token="test-token-1234567890", edition="trial")
    try:
        client = TestClient(app)
        info = client.get("/api/info", headers={"X-App-Token": "test-token-1234567890"}).json()
        assert info["edition"] == "trial"
    finally:
        app.state.service.close()


def test_store_preserves_pronunciations_and_syncs_across_items(tmp_path):
    store = ProjectStore(tmp_path / "data", edition="full")
    p = store.create("Sync Test", "Q: Where is Qingdao?\nA: Qingdao is near the sea.\n\nQ: Do you like Qingdao's beach?\nA: Yes, Qingdao is lovely.\n")
    items = [dict(x) for x in p["items"]]
    items[0]["pronunciations"] = {"Qingdao": "Ching dow"}
    p = store.update(p["id"], {"items": items})

    # Insert a new question at the top: shifted items keep pronunciations!
    shifted_text = "Q: New intro question?\nA: Hello.\n\n" + p["text"]
    p2 = store.update(p["id"], {"text": shifted_text})
    assert len(p2["items"]) == 3
    assert p2["items"][1]["pronunciations"] == {"Qingdao": "Ching dow"}

    # Batch sync applies rule to all items mentioning Qingdao.
    p3, matched = store.sync_pronunciation(p["id"], "Qingdao", "Ching dow")
    assert matched == 1
    assert p3["items"][1]["pronunciations"]["Qingdao"] == "Ching dow"
    assert p3["items"][2]["pronunciations"]["Qingdao"] == "Ching dow"
    assert p3["items"][0].get("pronunciations") in ({}, None)


def test_server_sync_pronunciation_and_save_export_to_folder(tmp_path):
    app = create_app(data_dir=tmp_path / "data", token="test-token-1234567890")
    try:
        client = TestClient(app)
        headers = {"X-App-Token": "test-token-1234567890"}
        created = client.post("/api/projects", headers=headers, json={
            "name": "Demo",
            "text": "Q: Visit Qingdao?\nA: Yes.\n\nQ: Why Qingdao?\nA: Good weather.\n",
        }).json()
        pid = created["id"]
        res = client.post(f"/api/projects/{pid}/pronunciations/sync", headers=headers,
                          json={"source": "Qingdao", "replacement": "Ching dow"})
        assert res.status_code == 200
        assert res.json()["matched_count"] == 2

        # Friendly Chinese 422 error on invalid JSON body types
        bad = client.post(f"/api/projects/{pid}/pronunciations/sync", headers=headers, json={})
        assert bad.status_code == 422
        assert isinstance(bad.json().get("detail"), str)

        # Save-to-folder copies latest export files into a clean subfolder under an existing destination
        export_dir = app.state.store.directory(pid) / "exports" / "exp1"
        (export_dir / "tracks").mkdir(parents=True)
        (export_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
        (export_dir / "tracks" / "01.mp3").write_bytes(b"ID3fake")
        proj = app.state.store.load(pid)
        first = proj["items"][0]
        proj["exports"] = {
            "export_id": "exp1",
            "directory": str(export_dir),
            "files": ["index.html", "tracks/01.mp3"],
            "source_snapshot": {"items": [first], "settings": proj["settings"]},
            "tracks": [{"id": first["id"], "question": first["question"], "cues": first["cues"],
                        "answer": first["answer"], "mode": "qa"}],
        }
        app.state.store.save(proj)

        dest = tmp_path / "exported_copy"
        dest.mkdir()
        saved = client.post(f"/api/projects/{pid}/exports/save-to-folder", headers=headers,
                            json={"destination": str(dest), "open_folder": False})
        assert saved.status_code == 200
        body = saved.json()
        assert body["file_count"] == 2
        out_dir = Path(body["path"])
        assert (out_dir / "index.html").read_text(encoding="utf-8") == "<html>ok</html>"
        assert (out_dir / "tracks" / "01.mp3").read_bytes() == b"ID3fake"
    finally:
        app.state.service.close()


def test_parser_limits_spoken_text_and_subtitles_v2():
    # Zero-width characters & numbered/Markdown aliases
    clean = parse_text("\ufeff\u200bQ: Where do you live?\nCues:\n· First cue\n1、Second cue\nA: In a quiet town.\n")
    assert clean.valid and len(clean.items) == 1
    assert clean.items[0].cues == ["First cue", "Second cue"]

    bad_alias = parse_text("Q1: What is your name?\nA1: Alex.\n")
    assert not bad_alias.valid

    # Curly apostrophe folding & emoji inspection
    assert apply_pronunciations("It\u2019s great", {"It's": "It is"}) == "It is great"
    assert inspect_body("Hello 😊", item_id="q1", line=1, label="问题")

    # Natural English spoken-v2 expansions while keeping protected spans untouched
    assert spoken_text("I wake up at 8:00 and leave at 9:05 or 9:30.") == "I wake up at 8 o'clock and leave at 9 oh 5 or 9 30."
    assert spoken_text("Mr. Smith and Dr. Lee live in the U.S. at 7 a.m., e.g. Boston.") == "Mister Smith and Doctor Lee live in the US at 7 AM, for example Boston."
    assert spoken_text("I watch movies/films for work/study.") == "I watch movies or films for work or study."
    assert spoken_text("Visit https://example.com/8:00/e.g. now.") == "Visit https://example.com/8:00/e.g. now."
    assert spoken_text("At 8:00 sharp.", {"8:00": "eight"}) == "At eight sharp."
    assert SPOKEN_TEXT_VERSION == "spoken-v2"

    # Subtitles: suppress 160ms inter-sentence blank clear, keep >=0.5s clear and final clear
    sub = build_subtitles("Demo", [
        {"start_frame": 0, "end_frame": 24000, "text": "Sentence one."},
        {"start_frame": 24000 + 3840, "end_frame": 48000, "text": "Sentence two."},
        {"start_frame": 72000, "end_frame": 96000, "text": "Answer one."},
    ])
    blanks = [text for text, _ms in sub["events"] if text == ""]
    assert len(blanks) == 2  # after Sentence two (1.0s gap) and after Answer one (final), NOT after Sentence one (0.16s gap)
    assert "Sentence one." in sub["lrc"] and "Sentence two." in sub["lrc"]


def test_paths_updates_and_exporter_safety(tmp_path):
    assert is_unc_path(r"\\server\share\file.txt")
    assert not is_unc_path(r"C:\local\file.txt")
    assert https_url("https://example.com/release.json") is True
    for bad in ("http://example.com/a", "https://user:pass@example.com/a", "https://example.com/a\r\nb", "https://example.com/a\\b"):
        assert https_url(bad) is False

    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("hello", encoding="utf-8")
    atomic_replace(src, dst)
    assert dst.read_text(encoding="utf-8") == "hello"

    assert len(_safe_name("A" * 100 + "   ...")) <= 48
    assert not _safe_name("A" * 47 + ".xyz").endswith(".")
    assert _safe_name("COM0").startswith("_")
    assert _safe_name("LPT0").startswith("_")

    bad_wav = tmp_path / "corrupt.wav"
    bad_wav.write_bytes(b"not-a-valid-wav")
    from app.paths import file_sha
    with pytest.raises(ValueError):
        _validate({"duration_frames": 24000, "track_path": str(bad_wav),
                   "audio_sha256": file_sha(bad_wav), "segments": []}, 1)


def test_nsis_uninstall_guard_and_program_files_rejection(tmp_path):
    nsi = (ROOT / "installer" / "SpeakingAudioMaker.nsi").read_text("utf-8-sig")
    uninstall = nsi.split('Section "Uninstall"', 1)[1].split("SectionEnd", 1)[0]
    assert 'IfFileExists "$INSTDIR\\${APP_EXE}"' in uninstall
    assert "Windows 10 / 11" in nsi

    if os.name == "nt" and shutil.which("powershell.exe"):
        pf = os.environ.get("ProgramFiles")
        if pf:
            candidate = str(Path(pf) / "SpeakingAudioMaker")
            result = subprocess.run(
                [shutil.which("powershell.exe"), "-NoLogo", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "installer" / "RemoveOwnedFiles.ps1"),
                 "-InstallDirectory", candidate, "-Action", "Validate"],
                env={**os.environ, "LOCALAPPDATA": str(tmp_path)},
                capture_output=True, timeout=30, check=False,
            )
            assert result.returncode == 23


def test_build_site_production_and_preview(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    import build_site
    installer = tmp_path / "SpeakingAudioMaker-1.0.0-Setup.exe"
    source = tmp_path / "SpeakingAudioMaker-1.0.0-source.zip"
    materials = tmp_path / "SpeakingAudioMaker-1.0.0-materials.zip"
    for p in (installer, source, materials):
        p.write_bytes(b"test-payload")

    prod_dir = tmp_path / "site-prod"
    manifest = build_site.build(
        prod_dir, installer, source, materials,
        production=True,
        base_url="https://downloads.example.test/v1.0.0",
        mirror_url="https://mirror.example.test/file",
        support_url="https://support.example.test/tip",
    )
    assert manifest["preview_only"] is False
    assert "sales_available" not in manifest
    assert manifest["files"]["installer"]["url"] == "https://downloads.example.test/v1.0.0/SpeakingAudioMaker-1.0.0-Setup.exe"
    assert manifest["mirror_url"] == "https://mirror.example.test/file"
    assert manifest["support_url"] == "https://support.example.test/tip"
    assert "rc" not in manifest["notes"]
    assert (prod_dir / "downloads" / "ielts-2026-09-12-qa.txt").is_file()
    assert (prod_dir / "downloads" / "ielts-2026-09-12-questions.txt").is_file()
    assert not (prod_dir / "downloads" / installer.name).exists()
    qr_ids = {q["id"] for q in manifest.get("tip_qr_codes", [])}
    assert qr_ids == {"wechat", "alipay"}
    assert (prod_dir / "assets" / "support" / "wechat-tip.jpg").is_file()
    assert (prod_dir / "assets" / "support" / "alipay-tip.jpg").is_file()

    with pytest.raises(ValueError):
        build_site.build(tmp_path / "bad-site", installer, source, materials,
                         support_url="http://insecure.example.test")


def test_publish_update_manifest_signs_and_validates(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    import publish_update_manifest
    from app.updates import UpdateManager

    key_path = tmp_path / "update-key.dpapi"
    pub = publish_update_manifest.keygen(key_path)
    installer = tmp_path / "SpeakingAudioMaker-1.1.0-Setup.exe"
    installer.write_bytes(b"installer-binary-fixture" * 100)
    out = tmp_path / "updates.json"
    info = publish_update_manifest.build_and_sign_manifest(
        installer=installer,
        version="1.1.0",
        installer_url="https://github.com/DiveIntoPresent/speaking-walkman/releases/download/v1.1.0/SpeakingAudioMaker-1.1.0-Setup.exe",
        key_path=key_path,
        output=out,
        notes="正式版发布",
    )
    assert info["saved"] is True and info["version"] == "1.1.0"
    signed = json.loads(out.read_text("utf-8"))
    manager = UpdateManager(tmp_path / "prefs", {
        "channel": "stable",
        "manifest_url": "https://diveintopresent.github.io/speaking-walkman/updates.json",
        "download_page": "https://diveintopresent.github.io/speaking-walkman/tools/speaking-audio-maker/",
        "trusted_keys": {pub["key_id"]: pub["public_key"]},
    }, "1.0.0", fetcher=lambda _: signed)
    status = manager.check()
    assert status["state"] == "available"
    assert status["available"]["version"] == "1.1.0"
    assert status["available"]["installer"]["sha256"] == info["installer_sha256"]


def test_cuda_auto_detect_self_test_and_cpu_fallback(monkeypatch, tmp_path):
    import queue
    import threading
    from types import SimpleNamespace
    import numpy as np
    from app.engine import SpeechEngine, model_signature, worker_main
    from app.estimation import cpu_profile

    cfg = {"model_path": "unused.onnx", "voices_path": "unused.bin", "models_dir": ".",
           "sha256": "m-sha", "voices_sha256": "v-sha"}
    monkeypatch.setattr("app.engine.ascii_espeak_data", lambda: ("dict", "lib"))

    # Case 1: CUDA available and self-test succeeds -> activates CUDAExecutionProvider
    created_providers = []
    class OkSession:
        def __init__(self, path, sess_options, providers):
            created_providers.append(list(providers))
            self._p = list(providers)
        def get_providers(self):
            return self._p
    class OkKokoro:
        @staticmethod
        def from_session(session, voices, **kwargs):
            t = np.arange(7200, dtype=np.float32) / 24000
            return SimpleNamespace(create=lambda *a, **k: ((0.1 * np.sin(2 * np.pi * 220 * t)).astype(np.float32), 24000))
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(
        SessionOptions=SimpleNamespace, InferenceSession=OkSession,
        get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
    ))
    monkeypatch.setitem(sys.modules, "kokoro_onnx", SimpleNamespace(Kokoro=OkKokoro))
    monkeypatch.setitem(sys.modules, "kokoro_onnx.config", SimpleNamespace(EspeakConfig=SimpleNamespace))
    eng = SpeechEngine(cfg)
    assert eng.execution_profile["provider"] == "CUDAExecutionProvider"
    assert created_providers[0][0] == "CUDAExecutionProvider"

    # Case 2: CUDA self-test raises runtime error -> seamlessly falls back to CPUExecutionProvider
    attempts = []
    class FailCudaSession:
        def __init__(self, path, sess_options, providers):
            attempts.append(list(providers))
            self._p = list(providers)
            if "CUDAExecutionProvider" in providers:
                raise RuntimeError("cublasLt64_12.dll not found")
        def get_providers(self):
            return self._p
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(
        SessionOptions=SimpleNamespace, InferenceSession=FailCudaSession,
        get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
    ))
    eng_fb = SpeechEngine(cfg)
    assert eng_fb.execution_profile["provider"] == "CPUExecutionProvider"
    assert "cublasLt64_12.dll" in eng_fb.execution_profile.get("fallback_reason", "")
    assert attempts[-1] == ["CPUExecutionProvider"]

    # Case 3: Mid-job GPU runtime error -> worker drops CUDA, rebuilds CPU engine, and completes item
    calls = []
    def mock_builder(config, execution=None):
        is_cpu = bool(execution and execution.get("force_cpu"))
        calls.append("cpu" if is_cpu else "cuda")
        fake = SpeechEngine.__new__(SpeechEngine)
        fake.signature = model_signature(cfg)
        fake.execution_profile = (cpu_profile() if is_cpu else
                                  {**cpu_profile(), "provider": "CUDAExecutionProvider", "device_name": "Mock RTX"})
        if not is_cpu:
            def boom(*args, **kwargs):
                raise RuntimeError("CUDA out of memory")
            fake.create = boom
        else:
            t = np.arange(7200, dtype=np.float32) / 24000
            fake.create = lambda *a, **k: (0.12 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
        return fake
    monkeypatch.setattr("app.engine.SpeechEngine", mock_builder)
    item = QuestionItem(id="q1", question="Where do you live?", answer="Near a park.")
    req_q, resp_q = queue.Queue(), queue.Queue()
    req_q.put({"job_id": "j1", "attempt_id": 1, "items": [item.model_dump()],
               "settings": GenerationSettings().model_dump(),
               "work_dirs": {"q1": str(tmp_path / "q1")}, "edition": "full"})
    req_q.put(None)
    worker_main(req_q, resp_q, threading.Event(), cfg)
    events = list(resp_q.queue)
    assert calls == ["cuda", "cpu"]
    assert events[-1]["event"] == "done"
    assert events[-1]["execution_profile"]["provider"] == "CPUExecutionProvider"
    assert "CUDA out of memory" in events[-1]["execution_profile"].get("fallback_reason", "")
