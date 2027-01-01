"""Line-aware parser for the small, user-editable Q:/A: TXT grammar."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field

from .domain import ParseIssue, ParseResult, QuestionItem
from .limits import inspect_body, normalize_text


_ZERO_WIDTH = re.compile(r"[\ufeff\u200b\u200c\u200d\u2060]")
_LABEL = re.compile(r"^\s*(Q|A|Topic|Part|Cues)\s*[:：]\s*(.*)$", re.IGNORECASE)
_ALIAS = re.compile(
    r"^\s*(?:[#>*_`\-•·●]+\s*)*(?:"
    r"(?:Question|Answer|Cue|Topics|Parts)\s*\d*"
    r"|(?:Q|A|Topic|Part|Cues)\s*\d+"
    r"|(?=[#>*_`\-•·●])(?:[#>*_`\-•·●]+\s*)*(?:Q|A|Topic|Part|Cues)"
    r")\s*[*_`]*\s*[:：]",
    re.IGNORECASE,
)
_ALIAS_WRAPPED = re.compile(
    r"^\s*[#>*_`\-•·●]+\s*(?:Q|A|Topic|Part|Cues)\s*\d*\s*[*_`]*\s*[:：]",
    re.IGNORECASE,
)
_BULLET = re.compile(r"^(?:(?:[-*•·●▪–—]|\d+[.)]|\(\d+\))(?:\s+|$)|\d+[、．]\s*)")


@dataclass
class _Draft:
    identifier: str
    topic: str
    part: int | None
    lines: dict[str, int]
    question: list[str] = field(default_factory=list)
    answer: list[str] = field(default_factory=list)
    cues: list[str] = field(default_factory=list)
    cue_lines: list[int] = field(default_factory=list)
    section: str = "question"
    has_answer: bool = False
    has_cues: bool = False


def parse_text(text: str) -> ParseResult:
    result = ParseResult()
    topic, part = "未分组", None
    metadata_lines: dict[str, int] = {}
    current: _Draft | None = None
    lines = [_ZERO_WIDTH.sub("", raw) for raw in unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n").split("\n")]

    def error(line: int, message: str, identifier: str | None = None) -> None:
        result.issues.append(ParseIssue(line=line, message=message, item_id=identifier))

    def finish() -> None:
        nonlocal current
        if current is None:
            return
        question = normalize_text("\n".join(current.question))
        answer = normalize_text("\n".join(current.answer))
        for source, values in (("question", current.question), ("answer", current.answer)):
            first_body = next((offset for offset, value in enumerate(values) if value.strip()), 0)
            if first_body and source in current.lines:
                current.lines[source + "_body"] = current.lines[source] + first_body
        cues = [normalize_text(cue) for cue in current.cues if normalize_text(cue)]
        current.lines.update({f"cue_{index}": line for index, line in enumerate(current.cue_lines)})
        item = QuestionItem(id=current.identifier, topic=current.topic, part=current.part,
                            question=question, answer=answer, cues=cues, source_lines=current.lines)
        result.items.append(item)
        if not question:
            error(current.lines["question"], "Q: 后缺少问题，请填写英文问题。", current.identifier)
        if current.has_cues and not cues:
            error(current.lines["cues"], "Cues: 后没有提示点，请填写或删除此标签。", current.identifier)
        for label, body, source in (("问题", "\n".join(current.question), "question"), ("答案", "\n".join(current.answer), "answer")):
            result.content_issues.extend(inspect_body(body, item_id=item.id, line=current.lines.get(source, current.lines["question"]), label=label))
        for index, cue in enumerate(cues):
            result.content_issues.extend(inspect_body(cue, item_id=item.id, line=current.lines.get(f"cue_{index}", current.lines.get("cues", current.lines["question"])), label="提示点"))
        current = None

    for number, line in enumerate(lines, start=1):
        match = _LABEL.match(line)
        if match:
            label, content = match.group(1).lower(), match.group(2).strip()
            if label in {"topic", "part"}:
                if current is not None:
                    finish()
                if label == "topic":
                    topic = normalize_text(content) or "未分组"
                    metadata_lines["topic"] = number
                else:
                    value = unicodedata.normalize("NFKC", content)
                    if not value:
                        part = None
                        metadata_lines["part"] = number
                    elif value not in {"1", "2", "3"}:
                        error(number, "Part: 后只填写 1、2 或 3；清空可重置为未分类。")
                    else:
                        part = int(value)
                        metadata_lines["part"] = number
                continue
            if label == "q":
                finish()
                current = _Draft(identifier=f"q{len(result.items) + 1:04d}", topic=topic, part=part,
                                 lines={**metadata_lines, "question": number}, question=[content])
                continue
            if current is None:
                error(number, f"{match.group(1)}: 前缺少 Q:，请先填写问题。")
                continue
            if label == "a":
                if current.has_answer:
                    error(number, "同一道题重复出现 A:；新题请使用 Q: 开始。", current.identifier)
                else:
                    current.has_answer = True
                    current.lines["answer"] = number
                current.section = "answer"
                current.answer.append(content)
            elif label == "cues":
                if current.has_answer:
                    error(number, "Cues: 必须位于 Q: 和 A: 之间。", current.identifier)
                    current.answer.append("")
                    continue
                if current.has_cues:
                    error(number, "同一道题重复出现 Cues:。", current.identifier)
                else:
                    current.has_cues = True
                    current.lines["cues"] = number
                current.section = "cues"
                if content:
                    cue = _BULLET.sub("", content)
                    if normalize_text(cue):
                        current.cues.append(cue)
                        current.cue_lines.append(number)
                    else:
                        error(number, "提示点只有项目符号，请填写英文内容或删除此行。", current.identifier)
            continue
        if _ALIAS.match(line) or _ALIAS_WRAPPED.match(line):
            error(number, "未识别的格式标签：请使用标准行首 Q:、A:、Topic:、Part: 或 Cues:（不要带题号或 Markdown 符号）。", current.identifier if current else None)
            if current is not None and current.section in {"question", "answer"}:
                getattr(current, current.section).append("")
            continue
        if current is None:
            if line.strip():
                error(number, "这行不属于任何题目；请用 Q: 开始，分类使用 Topic: 或 Part:。")
            continue
        if current.section == "cues":
            if line.strip():
                cue = _BULLET.sub("", line.strip())
                if normalize_text(cue):
                    current.cues.append(cue)
                    current.cue_lines.append(number)
                else:
                    error(number, "提示点只有项目符号，请填写英文内容或删除此行。", current.identifier)
        else:
            getattr(current, current.section).append(line)
    finish()
    if not result.items:
        error(1, "没有找到题目，请按模板填写至少一个 Q: 和英文问题。")
    return result


def repair_contexts(text: str, issues: Sequence[ParseIssue], items: Sequence[QuestionItem]) -> list[dict]:
    """Bound structural problems to editable original ranges, never parsed output.

    Ranges are inclusive 1-based logical lines. Text includes its original line
    terminator, allowing clients to splice it without rewriting unrelated lines.
    """
    lines = re.split(r"\r\n|\r|\n", text)
    starts = [0] + [match.end() for match in re.finditer(r"\r\n|\r|\n", text)]
    boundaries = []
    for number, line in enumerate(lines, 1):
        match = _LABEL.match(line.lstrip("\ufeff") if number == 1 else line)
        if match and match.group(1).lower() in {"q", "topic", "part"}:
            boundaries.append(number)
    item_lines = {item.id: item.source_lines["question"] for item in items}
    grouped: dict[tuple[int, int], list[ParseIssue]] = {}
    for issue in issues:
        location = min(max(1, issue.line), len(lines))
        start = item_lines.get(issue.item_id)
        if start is None:
            start = max((number for number in boundaries if number <= location), default=1)
        end = next((number - 1 for number in boundaries if number > start), len(lines))
        start, end = min(start, location), max(end, location)
        grouped.setdefault((start, end), []).append(issue)
    merged = []
    for (start, end), found in sorted(grouped.items()):
        if merged and start <= merged[-1]["end_line"]:
            merged[-1]["end_line"] = max(merged[-1]["end_line"], end)
            merged[-1]["issues"].extend(found)
        else:
            merged.append({"start_line": start, "end_line": end, "issues": list(found)})
    for index, context in enumerate(merged, 1):
        start, end = context["start_line"], context["end_line"]
        context.update(id=f"repair-{index}",
                       text=text[starts[start - 1]:starts[end] if end < len(starts) else len(text)],
                       before="\n".join(lines[max(0, start - 3):start - 1]),
                       after="\n".join(lines[end:min(len(lines), end + 2)]),
                       issues=[issue.model_dump() for issue in context["issues"]])
    return merged


def serialize_items(items: Sequence[QuestionItem]) -> str:
    """Save editable originals in the same public TXT grammar (no voice overrides)."""
    blocks: list[str] = []
    previous_topic: str | None = None
    previous_part: int | None | object = object()
    for item in items:
        lines: list[str] = []
        topic = normalize_text(item.topic) or "未分组"
        if topic != previous_topic:
            lines.append("Topic: " + ("" if topic == "未分组" else topic))
        if item.part != previous_part:
            lines.append("Part: " + (str(item.part) if item.part is not None else ""))
        if lines:
            lines.append("")
        lines.append("Q: " + normalize_text(item.question))
        if item.cues:
            lines.append("Cues:")
            lines.extend("- " + normalize_text(cue) for cue in item.cues)
        lines.append("A: " + normalize_text(item.answer))
        blocks.append("\n".join(lines))
        previous_topic, previous_part = topic, item.part
    return "\n\n".join(blocks).rstrip() + ("\n" if blocks else "")
