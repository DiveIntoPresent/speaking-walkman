"""Exercise a frozen app using original public examples over loopback HTTP."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import http.cookiejar
import io
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from mutagen.id3 import ID3

SAMPLE = """Topic: Everyday life
Part: 1
Q: Do you enjoy reading?
A: Yes, I do. Reading helps me relax after a busy day.

Q: Do you use AI at work?
A:

Topic: A journey
Part: 2
Q: Describe a journey you enjoyed. You should say:
Cues:
- Where you went
- Who you went with
- What you did
- Why you enjoyed it

"""


def file_sha256(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def job_submission(plan, payload=None, *, resume=False):
    """The resume endpoint forbids the preview-only resume flag."""
    for field in ("selected_count", "generate_count", "reusable_count", "export_count"):
        assert type(plan[field]) is int and plan[field] >= 0
    assert isinstance(plan["revision"], str) and plan["revision"]
    assert type(plan["requires_confirmation"]) is bool
    submission = {**({} if resume else (payload or {})), "expected_revision": plan["revision"],
                  "confirm_regeneration": plan["requires_confirmation"]}
    return "job/resume" if resume else "jobs", submission


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--exe", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--edition", choices=("full", "trial"), default="full")
    p.add_argument("--expected-version", default=None, help="Optional version string to assert against /api/info")
    p.add_argument("--require-provider", choices=("CPUExecutionProvider", "CUDAExecutionProvider"),
                   help="Optionally fail if the actual generated records did not use this provider")
    p.add_argument("--wait-project", type=Path,
                   help="Optional read-only guard: stop this test if an existing recording becomes active")
    args = p.parse_args()
    last_guard = 0.0
    def guard_existing_recording(force=False):
        nonlocal last_guard
        if args.wait_project and (force or time.monotonic() - last_guard >= 5):
            protected = json.loads(args.wait_project.read_text("utf-8-sig"))
            last_guard = time.monotonic()
            if protected.get("job", {}).get("status") in {
                    "queued", "benchmarking", "loading", "running", "cancelling", "exporting"}:
                raise RuntimeError("Existing recording is active; this smoke test must not compete with it")
    guard_existing_recording(force=True)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    data = output / "中文路径 有空格" / "data"
    if data.exists():
        raise RuntimeError("Use a new smoke output directory; existing test data or running instances are preserved")
    env = os.environ.copy()
    env["PATH"] = str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32")
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        env.pop(key, None)
    env["CUDA_VISIBLE_DEVICES"] = ""
    started = time.perf_counter()
    process = subprocess.Popen([str(args.exe.resolve()), "--no-browser", "--no-tray", "--data-dir", str(data)],
                               env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    checks, base, token = {}, None, None
    observed_providers, observed_fallbacks = set(), []
    cookiejar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookiejar))

    def request(method, path, body=None, expected=200, auth=True):
        headers = {"X-App-Token": token} if auth else {}
        encoded = json.dumps(body).encode("utf-8") if body is not None else None
        if encoded:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(base + path, data=encoded, headers=headers, method=method)
        try:
            with opener.open(req, timeout=60) as response:
                code, payload, content_type = response.status, response.read(), response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            code, payload, content_type = exc.code, exc.read(), exc.headers.get("Content-Type", "")
        assert code == expected, (method, path.split("?", 1)[0], code, payload[:1000])
        return json.loads(payload) if "application/json" in content_type else payload

    def submit_job(pid, payload=None, *, resume=False):
        guard_existing_recording(force=True)
        selection = {"resume": True} if resume else (payload or {})
        plan = request("POST", f"/api/projects/{pid}/jobs/preview", selection)
        endpoint, submission = job_submission(plan, selection, resume=resume)
        return request("POST", f"/api/projects/{pid}/{endpoint}", submission)

    def wait_job(pid, target="completed", timeout=600):
        deadline = time.monotonic() + timeout
        previous = None
        while time.monotonic() < deadline:
            guard_existing_recording()
            job = request("GET", f"/api/projects/{pid}/job")
            state = (job["status"], job.get("progress", {}).get("done"))
            if state != previous:
                print(json.dumps({"job": state, "message": job.get("message")}, ensure_ascii=True), flush=True)
                previous = state
            if job["status"] == target or (target == "cancelled" and job["status"] == "completed"):
                if job["status"] == "completed":
                    saved = json.loads((data / "projects" / pid / "project.json").read_text("utf-8"))
                    observed_providers.update(r.get("execution_profile", {}).get("provider")
                                              for r in saved["records"].values())
                    if job.get("fallback_count"):
                        observed_fallbacks.append({"job_id": job["id"], "count": job["fallback_count"],
                                                   "reason": job.get("fallback_reason")})
                return job
            if job["status"] in {"failed", "cancelled"} and target != job["status"]:
                raise AssertionError(job)
            time.sleep(.25)
        raise TimeoutError("Frozen generation did not finish in time")

    def verify_subtitles(project):
        exported = project["exports"]
        status = exported["embedded_subtitles"]
        assert status["version"] == 1 and status["profile"] == "id3v2.3-uslt-lrc-sylt-v1"
        assert status["verified"] is True and status["status"] == "verified"
        assert status["track_count"] == len(exported["tracks"]) and status["includes_full_mp3"]
        prefix = exported["index_url"].rsplit("/", 1)[0] + "/"
        manifest = request("GET", prefix + "export.json")
        assets = [(manifest["full_mp3"], manifest["lrc"], manifest["full_audio"])]
        assets.extend((track["mp3"], track["lrc"], track["audio"]) for track in manifest["tracks"])
        for mp3, lrc, audio_stats in assets:
            payload = request("GET", prefix + urllib.parse.quote(mp3, safe="/"))
            text = request("GET", prefix + urllib.parse.quote(lrc, safe="/")).decode("utf-8-sig")
            tag = ID3(io.BytesIO(payload))
            assert tag.version == (2, 3, 0)
            assert len(tag.getall("USLT")) == len(tag.getall("SYLT")) == 1
            uslt, sylt = tag.getall("USLT")[0], tag.getall("SYLT")[0]
            assert uslt.text == text and uslt.lang == sylt.lang == "eng"
            assert uslt.desc == sylt.desc == "" and int(uslt.encoding) == int(sylt.encoding) == 1
            expected = []
            for line in text.splitlines():
                match = re.fullmatch(r"\[(\d+):(\d{2})\.(\d{2})\](.*)", line)
                if match:
                    minute, second, centisecond, words = match.groups()
                    stamp = int(minute)*60000 + int(second)*1000 + int(centisecond)*10
                    expected.append((("\n" if expected and words else "") + words, stamp))
            assert sylt.format == 2 and sylt.type == 1 and sylt.text == expected
            assert audio_stats["sha256"] == hashlib.sha256(payload).hexdigest()
            assert audio_stats["bytes"] == len(payload)
            assert audio_stats["embedded_subtitles"]["verified"]
        return len(assets)

    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Frozen process exited: {process.returncode}")
            state = data / "instance.json"
            if state.is_file():
                instance = json.loads(state.read_text("utf-8"))
                base, token = instance["base"], instance["token"]
                try:
                    info = request("GET", "/api/info")
                    break
                except (OSError, AssertionError):
                    pass
            time.sleep(.25)
        else:
            raise TimeoutError("Frozen app did not start")
        assert info["edition"] == args.edition and info["model"]["available"]
        checks["frozen_start_without_python_path"] = True
        if args.expected_version:
            assert info["version"] == args.expected_version
        assert info["model"]["id"] == "fp32"
        assert info["model"]["size_mb"] > 300 and "FP32" in info["model"]["name"]
        selected = json.loads((args.exe.parent / "_internal/models/selected.json").read_text("utf-8"))
        assert selected["id"] == "fp32" and not selected.get("vocab_filename")
        weights = args.exe.parent / "_internal/models" / selected["filename"]
        assert file_sha256(weights) == selected["sha256"]
        checks["fp32_model_resource_hash_and_vocab"] = True
        runtime = request("GET", "/api/status")
        assert runtime["mode"] in ("cpu", "cuda")
        assert runtime["profile"]["provider"] in ("CPUExecutionProvider", "CUDAExecutionProvider")
        checks["initial_model_and_runtime"] = {"model": info["model"], "runtime": runtime}
        duplicate = subprocess.Popen([str(args.exe.resolve()), "--no-browser", "--no-tray", "--data-dir", str(data)],
                                     env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert duplicate.wait(timeout=60) == 0
        assert json.loads((data / "instance.json").read_text("utf-8"))["pid"] == process.pid
        checks["single_instance_reuses_server"] = True
        catalog = request("GET", "/api/banks")
        for entry in catalog["banks"]:
            expected_label = "参考题库（问答版）" if entry["mode"] == "qa" else "参考题库（纯问题版）"
            assert expected_label in entry["title"] and "参考题库" in entry["filename"]
            payload = request("GET", entry["download_url"])
            assert hashlib.sha256(payload).hexdigest() == entry["sha256"]
            bank = request("POST", "/api/projects", {"name": entry["title"],
                           "text": payload.decode("utf-8-sig")})
            assert bank["settings"]["mode"] == "auto"
            assert len(bank["items"]) == 588
            assert Counter(i["part"] for i in bank["items"]) == {1: 209, 2: 55, 3: 324}
            assert sum(len(i["cues"]) for i in bank["items"]) == 225
            assert len({i["topic"] for i in bank["items"]}) == 88
            if entry["mode"] == "questions":
                question_bank = bank
                assert bank["question_only_count"] == 588 and bank["ready_count"] == 588
        checks["both_banks_hashes_full_588_storage_and_distribution"] = True
        assert request("GET", "/api/imports", expected=404)["detail"] == "Not Found"
        checks["legacy_import_api_removed"] = True
        help_assets = request("GET", "/api/help-assets")
        assert set(help_assets) == {"example"}
        assert not (args.exe.parent / "_internal/assets/AI整理提示词.txt").exists()
        checks["example_available_and_ai_prompt_removed"] = True
        malformed = "orphan text\n\nQ: Missing answer?\n\nQ: Other?\nA: Yes.\nA: duplicate\n"
        preview = request("POST", "/api/preview", {"text": malformed})
        assert not preview["valid"] and preview["repair_contexts"]
        raw_lines = malformed.splitlines(keepends=True)
        for context in preview["repair_contexts"]:
            assert context["text"] == "".join(raw_lines[context["start_line"]-1:context["end_line"]])
        checks["format_repair_source_spans_preserve_raw_text"] = True
        if args.edition == "trial":
            draft = request("POST", "/api/projects", {"name": "over-limit", "text": "Q: Ready?\nA: Yes.\n"*4})
            rejected = request("POST", f'/api/projects/{draft["id"]}/jobs', {}, expected=400)
            assert rejected["issues"]
            checks["trial_direct_api_cap"] = True
        project = request("POST", "/api/projects", {"name": "原创示例 验收", "text": SAMPLE})
        assert project["settings"]["mode"] == "auto"
        assert project["qa_count"] == 1 and project["question_only_count"] == 2
        assert project["question_only_summary"]["count"] == 2
        pid = project["id"]
        submit_job(pid)
        deadline = time.monotonic() + 420
        while time.monotonic() < deadline:
            guard_existing_recording()
            current = request("GET", f"/api/projects/{pid}/job")
            if current.get("progress", {}).get("done", 0) >= 1:
                break
            if current["status"] == "failed":
                raise AssertionError(current)
            time.sleep(.2)
        else:
            raise TimeoutError("No first audio record")
        request("POST", f"/api/projects/{pid}/job/cancel")
        cancelled = wait_job(pid, "cancelled")
        stored = json.loads((data / "projects" / pid / "project.json").read_text("utf-8"))
        first = stored["records"]["q0001"]
        first_modified = Path(first["track_path"]).stat().st_mtime_ns
        if cancelled["status"] == "cancelled":
            submit_job(pid, resume=True)
            wait_job(pid)
            assert Path(first["track_path"]).stat().st_mtime_ns == first_modified
            checks["cancel_resume_reuses_completed_audio"] = True
        else:
            checks["cancel_resume_reuses_completed_audio"] = "not_exercised_task_finished_before_cancel"
        project = request("GET", f"/api/projects/{pid}")
        assert len(project["exports"]["tracks"]) == 3
        assert project["exports"]["mode"] == "auto"
        stored = json.loads((data / "projects" / pid / "project.json").read_text("utf-8"))
        assert [stored["records"][sid]["mode"] for sid in ("q0001", "q0002", "q0003")] == ["qa", "questions", "questions"]
        for sid in ("q0002", "q0003"):
            r = stored["records"][sid]
            assert r["answer_frames"] == 0 and r["question_frames"] == r["duration_frames"]
        r = stored["records"]["q0001"]
        assert r["duration_frames"] - r["question_frames"] - r["answer_frames"] == 24000
        mixed_text = request("GET", project["exports"]["txt_url"]).decode("utf-8-sig")
        assert mixed_text.count("A: ") == 1 and mixed_text.count("You should say:") == 1
        checks["mixed_actual_audio_no_answer_pause_and_complete_subtitles"] = True
        # Read the token-authenticated index, then fetch relative audio with only its media cookie.
        ex = project["exports"]
        html = request("GET", ex["index_url"] + "?token=" + token, auth=False)
        assert b"<audio" in html and b"</html>" in html
        audio = request("GET", ex["full_mp3_url"], auth=False)
        assert len(audio) > 1000
        checks["export_index_relative_media_cookie"] = True
        archive = request("GET", ex["zip_url"])
        archive_path = output / "original-example-export.zip"
        archive_path.write_bytes(archive)
        with zipfile.ZipFile(archive_path) as z:
            assert any(x.endswith(".lrc") for x in z.namelist())
            assert "index.html" in z.namelist()
            for name in z.namelist():
                assert (output / "copied_export" / name).resolve().is_relative_to((output / "copied_export").resolve())
            z.extractall(output / "copied_export")
        checks["movable_mp3_lrc_txt_html_export"] = True
        checks["frozen_mp3_embedded_subtitles_match_lrc_and_final_hashes"] = verify_subtitles(project)
        # One mixed compilation must independently apply both pause settings.
        old_qa = stored["records"]["q0001"]
        old_qa_path = Path(old_qa["track_path"])
        old_qa_mtime = old_qa_path.stat().st_mtime_ns
        old_qa_hash = hashlib.sha256(old_qa_path.read_bytes()).hexdigest()
        mixed_settings = {**project["settings"], "pause_seconds": 3,
                          "unanswered_pause_seconds": {"part1": 2, "part2": 3, "part3": 4, "unclassified": 5}}
        request("PUT", f"/api/projects/{pid}", {"settings": mixed_settings})
        submit_job(pid, {"item_ids": ["q0001", "q0002", "q0003"]})
        wait_job(pid)
        project = request("GET", f"/api/projects/{pid}")
        stored = json.loads((data / "projects" / pid / "project.json").read_text("utf-8"))
        qa = stored["records"]["q0001"]
        assert qa["duration_frames"] - qa["question_frames"] - qa["answer_frames"] == 3 * 24000
        assert qa.get("response_wait_frames", 0) == 0
        assert qa["qa_pause_recomposed_from_audio_sha256"] == old_qa_hash
        assert old_qa_path.stat().st_mtime_ns == old_qa_mtime
        assert hashlib.sha256(old_qa_path.read_bytes()).hexdigest() == old_qa_hash
        checks["qa_pause_recomposition_preserves_original_speech_cache"] = True
        for sid, seconds in (("q0002", 2), ("q0003", 3)):
            record = stored["records"][sid]
            assert record["response_wait_frames"] == seconds * 24000
            assert record["duration_frames"] == record["question_frames"] + seconds * 24000
            assert record["segments"][-1]["end_frame"] <= record["question_frames"]
        assert stored["exports"]["total_frames"] == sum(r["duration_frames"] for r in stored["records"].values()) + 24000
        assert project["exports"]["tracks"][1]["start_seconds"] == (qa["duration_frames"] + 24000) / 24000
        assert request("GET", project["exports"]["txt_url"]).decode("utf-8-sig").count("A: ") == 1
        checks["mixed_compilation_uses_qa_and_unanswered_pauses_independently"] = True
        checks["mixed_pause_subtitles_remain_embedded_and_verified"] = verify_subtitles(project)
        items = project["items"]
        items[0]["answer"] = "Yes, I do. I usually read before going to bed."
        request("PUT", f"/api/projects/{pid}", {"items": items})
        submit_job(pid, {"item_ids": ["q0001"], "force": True})
        wait_job(pid)
        revised = request("GET", f"/api/projects/{pid}")
        assert len(revised["exports"]["tracks"]) == 3
        checks["single_item_regeneration_preserves_full_collection"] = True
        qid = question_bank["id"]
        ids = ["q0001", "q0210"]  # Part 1 and a complete Part 2 cue card.
        submit_job(qid, {"item_ids": ids})
        wait_job(qid)
        questions = request("GET", f"/api/projects/{qid}")
        stored = json.loads((data / "projects" / qid / "project.json").read_text("utf-8"))
        assert len(questions["exports"]["tracks"]) == 2
        assert all(r.get("mode") == "questions" and r["answer_frames"] == 0 and r["answer"] == ""
                   for r in stored["records"].values())
        transcript = request("GET", questions["exports"]["txt_url"]).decode("utf-8-sig")
        assert "You should say:" in transcript
        for sid in ids:
            item = next(i for i in questions["items"] if i["id"] == sid)
            assert item["question"] in transcript and all(cue in transcript for cue in item["cues"])
        checks["real_question_only_audio_and_all_cues_subtitles"] = True
        initial_q1_cache = stored["records"]["q0001"]["track_path"]
        initial_q1_mtime = Path(initial_q1_cache).stat().st_mtime_ns
        items = questions["items"]
        items[0]["answer"] = "Yes, I can. A clear plan makes this easier."
        request("PUT", f"/api/projects/{qid}", {"items": items})
        submit_job(qid, {"item_ids": ["q0001"], "force": True})
        wait_job(qid)
        answered = request("GET", f"/api/projects/{qid}")
        assert answered["qa_count"] == 1 and answered["question_only_count"] == 587
        assert len(answered["exports"]["tracks"]) == 2
        assert [track["mode"] for track in answered["exports"]["tracks"]] == ["qa", "questions"]
        assert items[0]["answer"] in request("GET", answered["exports"]["txt_url"]).decode("utf-8-sig")
        checks["answer_one_of_588_and_redo_mixed_collection"] = True
        items[0]["answer"] = ""
        request("PUT", f"/api/projects/{qid}", {"items": items})
        submit_job(qid, {"item_ids": ids})
        wait_job(qid)
        cleared = request("GET", f"/api/projects/{qid}")
        assert cleared["question_only_count"] == 588
        assert all(track["mode"] == "questions" for track in cleared["exports"]["tracks"])
        assert "A: " not in request("GET", cleared["exports"]["txt_url"]).decode("utf-8-sig")
        assert Path(initial_q1_cache).stat().st_mtime_ns == initial_q1_mtime
        checks["clearing_answer_reuses_prior_question_cache"] = True
        stored = json.loads((data / "projects" / qid / "project.json").read_text("utf-8"))
        speech_files = {sid: (Path(stored["records"][sid]["track_path"]),
                             Path(stored["records"][sid]["track_path"]).stat().st_mtime_ns)
                        for sid in ids}
        waits = {"part1": 2, "part2": 3, "part3": 4, "unclassified": 5}
        settings = {**cleared["settings"], "unanswered_pause_seconds": waits}
        request("PUT", f"/api/projects/{qid}", {"settings": settings})
        submit_job(qid, {"item_ids": ids})
        wait_job(qid)
        waited = request("GET", f"/api/projects/{qid}")
        stored = json.loads((data / "projects" / qid / "project.json").read_text("utf-8"))
        for sid, seconds in zip(ids, (2, 3)):
            record = stored["records"][sid]
            assert record["response_wait_frames"] == seconds * 24000
            assert record["duration_frames"] == record["question_frames"] + seconds * 24000
            assert record["segments"][-1]["end_frame"] <= record["question_frames"]
            assert record["render_signature"] and waited["records"][sid]["matches_current"]
            assert speech_files[sid][0].stat().st_mtime_ns == speech_files[sid][1]
        assert stored["exports"]["total_frames"] == sum(stored["records"][sid]["duration_frames"] for sid in ids)
        assert waited["exports"]["tracks"][1]["start_seconds"] == stored["records"][ids[0]]["duration_frames"] / 24000
        checks["nonzero_response_wait_includes_gap_and_last_item"] = True
        checks["response_wait_subtitles_clear_and_match_lrc"] = verify_subtitles(waited)
        p2_path = Path(stored["records"]["q0210"]["track_path"])
        p2_mtime = p2_path.stat().st_mtime_ns
        settings["unanswered_pause_seconds"] = {**waits, "part1": 4}
        request("PUT", f"/api/projects/{qid}", {"settings": settings})
        submit_job(qid, {"item_ids": ids})
        wait_job(qid)
        stored = json.loads((data / "projects" / qid / "project.json").read_text("utf-8"))
        assert stored["records"]["q0001"]["response_wait_frames"] == 4 * 24000
        assert Path(stored["records"]["q0210"]["track_path"]) == p2_path and p2_path.stat().st_mtime_ns == p2_mtime
        checks["changing_one_part_wait_preserves_other_render_and_all_speech"] = True
        for part, seconds in ((3, 4), (None, 5)):
            items = request("GET", f"/api/projects/{qid}")["items"]
            items[0]["part"] = part
            request("PUT", f"/api/projects/{qid}", {"items": items})
            submit_job(qid, {"item_ids": ids})
            wait_job(qid)
            stored = json.loads((data / "projects" / qid / "project.json").read_text("utf-8"))
            assert stored["records"]["q0001"]["response_wait_frames"] == seconds * 24000
            assert stored["records"]["q0001"]["part"] == part
        settings["unanswered_pause_seconds"] = {key: 0 for key in waits}
        request("PUT", f"/api/projects/{qid}", {"settings": settings})
        submit_job(qid, {"item_ids": ids})
        wait_job(qid)
        stored = json.loads((data / "projects" / qid / "project.json").read_text("utf-8"))
        for sid in ids:
            assert stored["records"][sid].get("response_wait_frames", 0) == 0
            assert speech_files[sid][0].stat().st_mtime_ns == speech_files[sid][1]
        assert stored["exports"]["total_frames"] == sum(stored["records"][sid]["duration_frames"] for sid in ids) + 24000
        checks["all_four_part_waits_and_zero_restore_reuse_original_speech"] = True
        providers = observed_providers
        assert providers and providers.issubset({"CPUExecutionProvider", "CUDAExecutionProvider"})
        if args.require_provider:
            assert providers == {args.require_provider}, ("Actual provider differs", providers)
        checks["actual_generation_providers"] = sorted(providers)
        checks["observed_fallbacks"] = observed_fallbacks
        checks["final_runtime"] = request("GET", "/api/status")
        diagnostics = request("GET", "/api/diagnostics")
        assert "Qingpu" not in json.dumps(diagnostics)
        checks["diagnostics_without_user_text"] = True
        report = {"status": "passed", "edition": args.edition, "exe": str(args.exe),
                  "elapsed_seconds": round(time.perf_counter()-started, 3), "checks": checks,
                  "clean_machine": False,
                  "note": "真实冻结程序、无Python PATH、中文含空格路径；计算设备见记录，不等同独立干净机器或所有显卡验收。"}
        (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
        print(json.dumps(report, ensure_ascii=True), flush=True)
    finally:
        if base:
            try:
                request("POST", "/api/shutdown")
            except OSError:
                pass
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=5)


if __name__ == "__main__":
    main()
