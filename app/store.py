from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
import threading
import uuid

from .domain import ExportOptions, GenerationSettings, QuestionItem, unanswered_wait_seconds, project_export_options
from .limits import normalize_text, readiness, validate_project_items
from .parser import parse_text, repair_contexts, serialize_items
from .paths import atomic_json, content_sha, read_json


def now():
    return datetime.now(timezone.utc).isoformat()


class InvalidContent(ValueError):
    def __init__(self, report):
        self.report = report
        super().__init__("请先修正格式或额度问题。")


class ProjectStore:
    def __init__(self, root: Path, edition: str):
        self.root, self.edition = Path(root).resolve(), edition
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        # A killed process leaves a recoverable task, never a permanent 'running'.
        for path in self.root.glob("*/project.json"):
            try:
                project = read_json(path)
                if not isinstance(project, dict):
                    continue
                job = project.get("job")
                if isinstance(job, dict) and job.get("status") in {"queued", "benchmarking", "loading", "running", "cancelling", "exporting"}:
                    job.update(status="interrupted", message="上次任务意外中断，可继续生成。")
                    atomic_json(path, project)
            except (OSError, ValueError, TypeError, AttributeError):
                pass

    def directory(self, project_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", project_id):
            raise KeyError("项目不存在。")
        return self.root / project_id

    def load(self, project_id: str) -> dict:
        with self.lock:
            try:
                project = read_json(self.directory(project_id) / "project.json")
                historical = {"mode": "qa", **project.get("settings", {})}
                project["settings"] = GenerationSettings.model_validate(historical).model_dump()
                project["export_options"] = project_export_options(project).model_dump()
                return project
            except FileNotFoundError as exc:
                raise KeyError("项目不存在。") from exc

    def save(self, project: dict):
        with self.lock:
            project["updated_at"] = now()
            atomic_json(self.directory(project["id"]) / "project.json", project)

    def list(self):
        rows = []
        with self.lock:
            for path in self.root.glob("*/project.json"):
                try:
                    p = read_json(path)
                    if not isinstance(p, dict) or not isinstance(p.get("items"), list):
                        continue
                    job = p.get("job") if isinstance(p.get("job"), dict) else {}
                    rows.append({key: p.get(key) for key in ("id", "name", "created_at", "updated_at")}
                                | {"item_count": len(p["items"]), "status": job.get("status", "idle")})
                except (OSError, ValueError, TypeError, AttributeError):
                    continue
        return sorted(rows, key=lambda r: r.get("updated_at", ""), reverse=True)

    def preview(self, text: str, mode: str = "auto"):
        if len(text) > 2_000_000:
            raise ValueError("TXT 文件过大，请拆分为不超过 1000 题的项目。")
        parsed = parse_text(text)
        report = validate_project_items(parsed.items)
        issues = []
        seen = set()
        for issue in [*parsed.issues, *report.issues]:
            key = (issue.line, issue.item_id, issue.message)
            if key not in seen:
                seen.add(key)
                issues.append(issue)
        return {"items": [x.model_dump() for x in parsed.items],
                "issues": [x.model_dump() for x in issues],
                "valid": parsed.valid and report.valid, "limits": report.model_dump(),
                "repair_contexts": repair_contexts(text, issues, parsed.items),
                **readiness(parsed.items, self.edition, "auto")}

    def create(self, name: str, text: str):
        result = self.preview(text)
        if not result["valid"]:
            raise InvalidContent(result)
        p = {"schema_version": 1, "id": uuid.uuid4().hex, "name": (name.strip() or "我的口语问答")[:80],
             "text": text, "items": result["items"], "settings": GenerationSettings().model_dump(),
             "export_options": ExportOptions().model_dump(),
             "created_at": now(), "updated_at": now(), "records": {}, "exports": None,
             "job": {"status": "idle", "progress": {"done": 0, "total": 0}, "message": "等待生成"}}
        self.save(p)
        return p

    def update(self, project_id: str, changes: dict):
        with self.lock:
            p = self.load(project_id)
            old_items = {x["id"]: x for x in p["items"]}
            old_settings = p["settings"].copy()
            old_records = p.get("records", {}).copy()
            old_options = project_export_options(p)
            # A saved edit may invalidate exports, but must not lose the last
            # successfully published compilation's membership.
            if not p.get("last_export_item_ids") and isinstance(p.get("exports"), dict):
                tracks = p["exports"].get("tracks", [])
                if tracks and all(isinstance(row, dict) and row.get("id") in old_items for row in tracks):
                    p["last_export_item_ids"] = [row["id"] for row in tracks]
            if not p.get("last_export_item_ids") and p.get("last_selection"):
                p["last_export_range_uncertain"] = True
            if p["job"]["status"] in {"queued", "benchmarking", "loading", "running", "cancelling", "exporting"}:
                raise ValueError("任务运行中，请先取消或等待完成后再编辑。")
            if "export_options" in changes:
                p["export_options"] = ExportOptions.model_validate(changes["export_options"]).model_dump()
            if isinstance(p.get("exports"), dict) and p["exports"].get("export_id"):
                p["last_successful_export_id"] = p["exports"]["export_id"]
            # A layout-only edit neither invalidates speech nor destroys the
            # interrupted task's immutable resume snapshot or published files.
            unchanged_content = all(key not in changes or changes[key] == p.get(key)
                                    for key in ("name", "text", "items", "settings"))
            if unchanged_content:
                baseline = (ExportOptions.model_validate(p["exports"].get("export_options", ExportOptions.legacy().model_dump()))
                            if isinstance(p.get("exports"), dict) else old_options)
                p["export_settings_changed"] = project_export_options(p) != baseline
                self.save(p)
                return p
            if "text" in changes and "items" in changes:
                raise ValueError("请分别保存原文编辑或逐题编辑。")
            if "text" in changes:
                parsed = self.preview(changes["text"])
                if not parsed["valid"]:
                    raise InvalidContent(parsed)
                # Preserve per-item pronunciations across TXT edits/reordering by content match.
                old_by_content: dict[tuple, list[dict]] = {}
                for old_item in p["items"]:
                    key = (normalize_text(old_item.get("question", "")),
                           tuple(normalize_text(c) for c in (old_item.get("cues") or [])),
                           normalize_text(old_item.get("answer", "")))
                    old_by_content.setdefault(key, []).append(old_item)
                merged_items = []
                for new_item in parsed["items"]:
                    key = (normalize_text(new_item.get("question", "")),
                           tuple(normalize_text(c) for c in (new_item.get("cues") or [])),
                           normalize_text(new_item.get("answer", "")))
                    bucket = old_by_content.get(key)
                    if bucket:
                        matched = bucket.pop(0)
                        if matched.get("pronunciations"):
                            new_item = {**new_item, "pronunciations": dict(matched["pronunciations"])}
                    merged_items.append(new_item)
                p["text"], p["items"] = changes["text"], merged_items
            if "items" in changes:
                items = [QuestionItem.model_validate(x) for x in changes["items"]]
                if len({x.id for x in items}) != len(items) or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", x.id) for x in items):
                    raise ValueError("题目编号重复或无效。")
                report = validate_project_items(items)
                if not report.valid:
                    raise InvalidContent({"valid": False, "issues": [x.model_dump() for x in report.issues],
                                          "limits": report.model_dump()})
                text = serialize_items(items)
                parsed = self.preview(text)
                def comparable(item):
                    if isinstance(item, dict):
                        item = QuestionItem.model_validate(item)
                    return (normalize_text(item.topic) or "未分组", item.part, normalize_text(item.question),
                            [normalize_text(cue) for cue in item.cues], normalize_text(item.answer))
                if not parsed["valid"] or [comparable(x) for x in items] != [comparable(x) for x in parsed["items"]]:
                    if parsed["valid"]:
                        parsed.update(valid=False, issues=[{"line": 1, "item_id": None, "severity": "error",
                                                           "message": "逐题编辑中的格式标签或提示点换行会改变题目内容，请改用原文编辑。"}])
                    raise InvalidContent(parsed)
                for item, roundtrip in zip(items, parsed["items"]):
                    item.source_lines = roundtrip["source_lines"]
                p["items"] = [x.model_dump() for x in items]
                p["text"] = text
            if "name" in changes:
                p["name"] = (changes["name"].strip() or "我的口语问答")[:80]
            if "settings" in changes:
                p["settings"] = GenerationSettings.model_validate(changes["settings"]).model_dump()
            p["settings"]["mode"] = "auto"
            # Cache is immutable/content-addressed. Revisions only invalidate published exports.
            p["exports"] = None
            p["records"] = {}
            from .engine import synthesis_signature
            before_settings = GenerationSettings.model_validate(old_settings)
            after_settings = GenerationSettings.model_validate(p["settings"])
            # Match existing records by content signature + wait seconds so inserting
            # or removing items in TXT does not discard unchanged audio records.
            old_records_by_sig: dict[tuple, list[dict]] = {}
            for old_sid, old_rec in old_records.items():
                if old_sid not in old_items:
                    continue
                old_item = QuestionItem.model_validate(old_items[old_sid])
                sig_key = (synthesis_signature(old_item, before_settings),
                           unanswered_wait_seconds(old_item, before_settings))
                old_records_by_sig.setdefault(sig_key, []).append(old_rec)
            for item in p["items"]:
                sid = item["id"]
                after = QuestionItem.model_validate(item)
                sig_key = (synthesis_signature(after, after_settings),
                           unanswered_wait_seconds(after, after_settings))
                # Prefer same-ID match when available, otherwise reuse content-identical record.
                matched_rec = None
                if sid in old_records and sid in old_items:
                    before = QuestionItem.model_validate(old_items[sid])
                    if (synthesis_signature(before, before_settings),
                            unanswered_wait_seconds(before, before_settings)) == sig_key:
                        matched_rec = old_records[sid]
                if matched_rec is None:
                    bucket = old_records_by_sig.get(sig_key)
                    if bucket:
                        matched_rec = bucket[0]
                if matched_rec is not None:
                    copied = {**matched_rec, "id": sid, "topic": item["topic"], "part": item["part"]}
                    if matched_rec.get("id") != sid and "render_signature" in copied and not copied.get("response_wait_frames", 0):
                        from .engine import render_signature
                        copied["render_signature"] = render_signature(copied)
                    p["records"][sid] = copied
            p["job"] = {"status": "idle", "progress": {"done": 0, "total": 0}, "message": "已保存，可生成"}
            self.save(p)
            return p

    def sync_pronunciation(self, project_id: str, source: str, replacement: str) -> tuple[dict, int]:
        """Apply one pronunciation rule to every item in the project containing that source term."""
        source, replacement = normalize_text(source), normalize_text(replacement)
        if not source or not replacement:
            raise ValueError("原文和希望的读法均不能为空。")
        from .limits import inspect_body
        if inspect_body(source, item_id=None, line=1, label="读音原文") or inspect_body(
                replacement, item_id=None, line=1, label="读音调整"):
            raise ValueError("读音调整须为英文内容，不能包含中文或控制字符。")
        folded_source = source.replace("\u2019", "'").replace("\u2018", "'")
        pattern = re.compile(r"(?<!\w)" + re.escape(folded_source) + r"(?!\w)", re.IGNORECASE)
        with self.lock:
            p = self.load(project_id)
            updated_items = []
            matched_count = 0
            for raw in p["items"]:
                item = dict(raw)
                body = "\n".join([item.get("question", ""), *(item.get("cues") or []), item.get("answer", "")])
                folded_body = normalize_text(body).replace("\u2019", "'").replace("\u2018", "'")
                if pattern.search(folded_body):
                    rules = dict(item.get("pronunciations") or {})
                    if rules.get(source) != replacement:
                        rules[source] = replacement
                        item["pronunciations"] = rules
                        matched_count += 1
                updated_items.append(item)
            if matched_count:
                p = self.update(project_id, {"items": updated_items})
            return p, matched_count

    def revision(self, p, model_signature):
        return content_sha({"items": p["items"], "settings": p["settings"], "model": model_signature,
                            "export_options": project_export_options(p).model_dump()})
