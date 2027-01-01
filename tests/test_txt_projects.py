import re

import pytest

from app.domain import QuestionItem
from app.limits import evaluate_limits
from app.parser import parse_text, repair_contexts
from app.paths import atomic_json, read_json
from app.store import InvalidContent, ProjectStore


def bank(count=588):
    return "Topic: 原创主题\nPart: 1\n\n" + "\n\n".join(f"Q: What do you enjoy doing, number {index}?\nA:" for index in range(count))


def test_trial_can_save_entire_question_bank_then_select_three(tmp_path):
    store = ProjectStore(tmp_path, "trial")
    project = store.create("Questions", bank())
    assert len(project["items"]) == 588
    assert project["settings"]["mode"] == "auto"
    preview = store.preview(project["text"])
    assert preview["valid"] and preview["pending_answer_count"] == 588
    assert preview["ready_count"] == 588 and preview["content_issues"] == []
    preview = store.preview(project["text"], mode="questions")
    assert preview["ready_count"] == 588 and preview["suggested_count"] == 3
    assert not evaluate_limits([QuestionItem.model_validate(row) for row in project["items"]], "trial", "questions").valid


@pytest.mark.parametrize("edition", ["trial", "full"])
def test_project_size_is_independent_of_generation_edition(tmp_path, edition):
    store = ProjectStore(tmp_path, edition)
    assert len(store.create("Maximum", bank(1000))["items"]) == 1000
    with pytest.raises(InvalidContent):
        store.create("Too many", bank(1001))
    with pytest.raises(ValueError, match="过大"):
        store.create("Too long", "Q: Why?\nA:" + "x" * 2_000_000)


def test_fill_one_answer_and_keep_other_pending_answers(tmp_path):
    store = ProjectStore(tmp_path, "trial")
    project = store.create("Draft", bank(4))
    project["items"][0]["answer"] = "I enjoy walking by the lake."
    updated = store.update(project["id"], {"items": project["items"]})
    assert [item["answer"] for item in updated["items"]] == ["I enjoy walking by the lake.", "", "", ""]
    preview = store.preview(updated["text"])
    assert preview["valid"] and preview["ready_ids"] == ["q0001", "q0002", "q0003", "q0004"]
    assert preview["pending_answer_ids"] == ["q0002", "q0003", "q0004"]
    assert evaluate_limits([QuestionItem.model_validate(updated["items"][0])], "trial").valid


def test_item_edit_refreshes_standard_txt_source_lines_without_changing_ids(tmp_path):
    store = ProjectStore(tmp_path, "full")
    project = store.create("Line positions", "Q: First?\nA: One.\nQ: Second?\nA:\n")
    project["items"][0]["id"] = "stable-first"
    project["items"][1]["id"] = "stable-second"
    project["items"][0]["answer"] = "First paragraph.\n\nSecond paragraph."
    updated = store.update(project["id"], {"items": project["items"]})
    assert [item["id"] for item in updated["items"]] == ["stable-first", "stable-second"]
    reparsed = parse_text(updated["text"])
    assert [item["source_lines"] for item in updated["items"]] == [item.source_lines for item in reparsed.items]


def test_unready_content_is_saveable_but_only_selected_spoken_content_generates(tmp_path):
    store = ProjectStore(tmp_path, "trial")
    project = store.create("Draft", "Q: Where?\nA: 待确认\nQ: Why?\nA: For fun.")
    rows = [QuestionItem.model_validate(row) for row in project["items"]]
    assert not evaluate_limits([rows[0]]).valid
    assert evaluate_limits([rows[1]]).valid
    assert evaluate_limits(rows, mode="questions").valid
    assert store.preview(project["text"])["content_issues"]


def test_content_issue_points_to_actual_body_line_after_empty_header(tmp_path):
    store = ProjectStore(tmp_path, "full")
    text = "Q:\nWhy?\nA:\n\n中文备注\n"
    preview = store.preview(text)
    assert preview["valid"]
    assert any(issue["line"] == 5 and "中文" in issue["message"] for issue in preview["content_issues"])


@pytest.mark.parametrize("text", ["Q:\nA: Yes.", "Q: Why?\nA: Yes.\nA: Again.", "Part: 9\nQ: Why?\nA:", "orphan\nQ: Why?\nA:"])
def test_structure_errors_block_save_without_dropping_original_text(tmp_path, text):
    store = ProjectStore(tmp_path, "full")
    preview = store.preview(text)
    assert not preview["valid"] and preview["repair_contexts"]
    with pytest.raises(InvalidContent):
        store.create("Invalid", text)
    assert not store.list()


def test_repair_contexts_preserve_exact_bom_newlines_and_unrelated_text():
    text = "\ufeffTopic: 湖边😀\r\nPart: 1\r\n\r\nQ: First?\r\nA: Fine.\r\n\r\nQ: Broken?\r\nA: One.\r\nA: Two.\r\n\r\nQ: Last?\r\nA: Good.\r\n"
    parsed = parse_text(text)
    contexts = repair_contexts(text, parsed.issues, parsed.items)
    assert len(contexts) == 1
    context = contexts[0]
    assert (context["start_line"], context["end_line"]) == (7, 10)
    assert context["text"] == "Q: Broken?\r\nA: One.\r\nA: Two.\r\n\r\n"
    starts = [0] + [match.end() for match in re.finditer(r"\r\n|\r|\n", text)]
    start, stop = starts[context["start_line"] - 1], starts[context["end_line"]]
    repaired = text[:start] + "Q: Broken?\r\nA: One. Two.\r\n\r\n" + text[stop:]
    assert repaired.startswith("\ufeffTopic: 湖边😀\r\n")
    assert repaired.endswith("Q: Last?\r\nA: Good.\r\n")
    assert parse_text(repaired).valid
    assert [item.question for item in parse_text(repaired).items] == ["First?", "Broken?", "Last?"]


def test_repair_groups_same_question_but_keeps_distinct_regions_separate():
    text = "orphan\n\nPart: 9\nQ:\nCues:\nA:\nA: duplicate\n\nQ: Last?\nA:\nA: again\n"
    parsed = parse_text(text)
    contexts = repair_contexts(text, parsed.issues, parsed.items)
    assert [(context["start_line"], context["end_line"]) for context in contexts] == [(1, 2), (3, 3), (4, 8), (9, 12)]
    assert len(contexts[2]["issues"]) == 3
    assert "Q: Last?" not in contexts[2]["text"]


def test_missing_answers_before_metadata_have_no_repair_context():
    text = "Q: Why?\nTopic: Home\nQ: Where?\nA:\n"
    parsed = parse_text(text)
    contexts = repair_contexts(text, parsed.issues, parsed.items)
    assert parsed.valid and not contexts
    assert [i.answer for i in parsed.items] == ["", ""]
    assert [i.topic for i in parsed.items] == ["未分组", "Home"]


@pytest.mark.parametrize("field,value", [("answer", "First.\nQ: Hidden?\nA: Hidden."), ("question", "Why?\nTopic: Hidden"),
                                         ("topic", "Name\nPart: 3"), ("cues", ["Where\nWho"])])
def test_item_edits_cannot_inject_format_labels_or_change_roundtrip(tmp_path, field, value):
    store = ProjectStore(tmp_path, "full")
    project = store.create("Safe", "Q: First?\nCues:\n- Where\nA:\n")
    previous = read_json(store.directory(project["id"]) / "project.json")
    project["items"][0][field] = value
    with pytest.raises(InvalidContent) as captured:
        store.update(project["id"], {"items": project["items"]})
    assert not captured.value.report["valid"]
    assert read_json(store.directory(project["id"]) / "project.json") == previous


def test_legacy_settings_default_to_qa_and_existing_records_remain(tmp_path):
    store = ProjectStore(tmp_path, "full")
    project = store.create("Legacy", "Q: Why?\nA: For fun.\n")
    project["settings"].pop("mode")
    project["records"] = {"q0001": {"status": "complete", "file": "legacy.mp3"}}
    path = store.directory(project["id"]) / "project.json"
    atomic_json(path, project)
    loaded = store.load(project["id"])
    assert loaded["settings"]["mode"] == "qa"
    assert loaded["records"] == project["records"]
    assert "mode" not in read_json(path)["settings"]
    updated = store.update(project["id"], {"name": "Renamed"})
    assert all(updated["records"]["q0001"][key] == value for key, value in project["records"]["q0001"].items())
    assert updated["settings"]["mode"] == "auto"


def test_new_save_ignores_legacy_mode_and_preview_always_describes_automatic_content(tmp_path):
    store = ProjectStore(tmp_path, "trial")
    project = store.create("Automatic", "Q: First?\nA: Yes.\nQ: Second?\nQ: Third?\nA:\n")
    preview = store.preview(project["text"], mode="qa")
    assert preview["valid"] and preview["qa_count"] == 1 and preview["question_only_count"] == 2
    assert preview["ready_ids"] == ["q0001", "q0002", "q0003"]
    assert [i["line"] for i in preview["question_only_summary"]["items"]] == [3, 4]
    updated = store.update(project["id"], {"settings": {"mode": "questions", "speed": 1.1}})
    assert updated["settings"]["mode"] == "auto" and updated["settings"]["speed"] == 1.1
    assert updated["items"][0]["answer"] == "Yes."


def test_answer_voice_and_pause_edits_only_invalidate_answered_audio(tmp_path):
    store = ProjectStore(tmp_path, "full")
    project = store.create("Mixed", "Q: First?\nA: Yes.\nQ: Second?\n")
    project["records"] = {i["id"]: {"status": "complete", "marker": i["id"]} for i in project["items"]}
    store.save(project)
    changed = {**project["settings"], "answer_voice": "af_heart", "pause_seconds": 5}
    saved = store.update(project["id"], {"settings": changed})
    assert set(saved["records"]) == {"q0002"}
    saved["records"]["q0001"] = {"status": "complete"}
    store.save(saved)
    saved["items"][1]["answer"] = "New answer."
    answered = store.update(saved["id"], {"items": saved["items"]})
    assert set(answered["records"]) == {"q0001"}
    answered["records"]["q0002"] = {"status": "complete"}
    store.save(answered)
    answered["items"][0]["answer"] = ""
    cleared = store.update(answered["id"], {"items": answered["items"]})
    assert set(cleared["records"]) == {"q0002"}


def test_legacy_question_only_record_with_answer_is_rebuilt_but_its_files_remain(tmp_path):
    store = ProjectStore(tmp_path, "full")
    project = store.create("Historical", "Q: First?\nA: Existing answer.\nQ: Second?\nA:\n")
    project["settings"]["mode"] = "questions"
    project["records"] = {i["id"]: {"mode": "questions"} for i in project["items"]}
    cache = store.directory(project["id"]) / "cache" / "old-track.wav"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"retained old recording")
    store.save(project)
    assert store.load(project["id"])["settings"]["mode"] == "questions"
    saved = store.update(project["id"], {"name": "Updated"})
    assert saved["settings"]["mode"] == "auto"
    assert set(saved["records"]) == {"q0002"}
    assert cache.read_bytes() == b"retained old recording"


def test_save_preserves_raw_missing_answer_labels_without_reserializing(tmp_path):
    store = ProjectStore(tmp_path, "full")
    original = "\ufeffTopic: Home\r\nQ: First?\r\n\r\nTopic: Travel\r\nQ: Second?\r\nA: Fine.\r\n\r\n"
    project = store.create("Raw", original)
    assert project["text"] == original
    assert len(project["items"]) == 2 and project["items"][0]["answer"] == ""
    assert store.update(project["id"], {"text": original})["text"] == original


def test_unanswered_waits_persist_and_legacy_load_defaults_without_rewriting(tmp_path):
    store = ProjectStore(tmp_path, "full")
    p = store.create("Waits", "Part: 2\nQ: Describe a trip.\n")
    assert p["settings"]["unanswered_pause_seconds"] == {"part1": 0, "part2": 0, "part3": 0, "unclassified": 0}
    values = {"part1": 30, "part2": 120, "part3": 60, "unclassified": 10}
    saved = store.update(p["id"], {"settings": p["settings"] | {"unanswered_pause_seconds": values}})
    assert store.load(p["id"])["settings"]["unanswered_pause_seconds"] == values
    saved["settings"].pop("unanswered_pause_seconds")
    store.save(saved)
    path = store.directory(p["id"]) / "project.json"
    original = path.read_bytes()
    assert store.load(p["id"])["settings"]["unanswered_pause_seconds"] == dict.fromkeys(values, 0)
    assert path.read_bytes() == original


@pytest.mark.parametrize("value", [-1, 601, 1.5, True, "30", None])
def test_invalid_unanswered_wait_rejects_save_atomically(tmp_path, value):
    store = ProjectStore(tmp_path, "full")
    p = store.create("Waits", "Q: Why?\n")
    path = store.directory(p["id"]) / "project.json"
    before = path.read_bytes()
    values = p["settings"]["unanswered_pause_seconds"] | {"part2": value}
    with pytest.raises(ValueError):
        store.update(p["id"], {"settings": p["settings"] | {"unanswered_pause_seconds": values}})
    assert path.read_bytes() == before


def test_wait_change_invalidates_only_affected_unanswered_records_and_keeps_cache_files(tmp_path):
    store = ProjectStore(tmp_path, "full")
    p = store.create("Mixed", "Part: 1\nQ: One?\nQ: Answered?\nA: Yes.\nPart: 2\nQ: Two?\nPart: 3\nQ: Three?\n")
    p["records"] = {item["id"]: {"marker": item["id"]} for item in p["items"]}
    cache = store.directory(p["id"]) / "cache" / "unchanged-speech.wav"
    cache.parent.mkdir()
    cache.write_bytes(b"speech cache retained")
    store.save(p)
    values = p["settings"]["unanswered_pause_seconds"] | {"part1": 40}
    updated = store.update(p["id"], {"settings": p["settings"] | {"unanswered_pause_seconds": values}})
    assert set(updated["records"]) == {"q0002", "q0003", "q0004"}
    assert cache.read_bytes() == b"speech cache retained"
    values["part2"] = 90
    again = store.update(p["id"], {"settings": updated["settings"] | {"unanswered_pause_seconds": values}})
    assert set(again["records"]) == {"q0002", "q0004"}


def test_part_edit_reuses_speech_and_keeps_record_only_when_effective_wait_is_unchanged(tmp_path):
    from app.domain import GenerationSettings, QuestionItem
    from app.engine import cache_key
    store = ProjectStore(tmp_path, "full")
    p = store.create("Part", "Part: 1\nQ: Same wording?\nQ: Answered?\nA: Yes.\n")
    values = {"part1": 30, "part2": 60, "part3": 30, "unclassified": 0}
    p["settings"]["unanswered_pause_seconds"] = values
    p["records"] = {item["id"]: {"marker": item["id"]} for item in p["items"]}
    store.save(p)
    config = {"sha256": "model", "voices_sha256": "voices"}
    old_key = cache_key(QuestionItem.model_validate(p["items"][0]), GenerationSettings.model_validate(p["settings"]), config)
    changed = [dict(item, part=3) for item in p["items"]]
    same = store.update(p["id"], {"items": changed})
    assert set(same["records"]) == {"q0001", "q0002"}
    assert all(record["part"] == 3 for record in same["records"].values())
    changed = [dict(item, part=2) for item in same["items"]]
    different = store.update(p["id"], {"items": changed})
    assert set(different["records"]) == {"q0002"}
    new_key = cache_key(QuestionItem.model_validate(different["items"][0]), GenerationSettings.model_validate(different["settings"]), config)
    assert new_key == old_key
