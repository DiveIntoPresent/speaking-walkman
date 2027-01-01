"""One authoritative quota and spoken-content validator for every entry point."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence

from .domain import GenerationSettings, ItemUsage, LimitReport, ParseIssue, QuestionItem, TextCounts, TextVariants, effective_settings
from .spoken_text import SPOKEN_TEXT_VERSION, SUPPORTED_SPOKEN_TEXT_VERSIONS, spoken_text


TRIAL_LIMITS = {"items": 3, "prompt_words": 120, "answer_words": 300, "total_words": 600, "characters": 6000}
FULL_ITEM_LIMIT = 1000
PROJECT_CHARACTER_LIMIT = 2_000_000
_ZERO_WIDTH = re.compile(r"[\ufeff\u200b\u200c\u200d\u2060]")
_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]")
_NON_ENGLISH_SCRIPT = re.compile(r"[\u3040-\u30ff\uac00-\ud7af\u0400-\u04ff\u0370-\u03ff\u0600-\u06ff\U0001f300-\U0001faff]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MAINTENANCE = re.compile(
    r"(?:\[(?:TODO|TBD|FIXME|ANSWER\s+HERE|YOUR\s+ANSWER|INSERT[^\]]*)\]"
    r"|\b(?:TODO|TBD|FIXME)\b|待确认|待作答|待补充|待核对)", re.IGNORECASE
)
_SAY = re.compile(r"\byou\s+should\s+say\s*[:：]?\s*$", re.IGNORECASE)
_RESERVED = re.compile(r"^\s*(?:Q|A|Topic|Part|Cues|Question|Answer|Cue|Topics|Parts)\s*[:：]", re.IGNORECASE | re.MULTILINE)


def normalize_text(text: str) -> str:
    """Normalize encoding/line whitespace without losing paragraph boundaries."""
    value = _ZERO_WIDTH.sub("", unicodedata.normalize("NFC", text))
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(re.sub(r"[^\S\n]+", " ", line).strip() for line in value.split("\n")).strip()


def count_words(text: str) -> int:
    """Unicode letters/digits form words; hyphens split, internal apostrophes stay."""
    return len(_WORD.findall(normalize_text(text)))


def _fold_apostrophes(value: str) -> str:
    return value.replace("\u2019", "'").replace("\u2018", "'")


def apply_pronunciations(text: str, replacements: Mapping[str, str]) -> str:
    """Apply bounded literal substitutions once (longest match wins, no cascade)."""
    if not replacements:
        return normalize_text(text)
    normalized: dict[str, str] = {}
    folded_map: dict[str, str] = {}
    for source, target in replacements.items():
        key, value = normalize_text(source), normalize_text(target)
        if not key or not value:
            raise ValueError("读音调整的原文与替换读法都不能为空。")
        folded_key = _fold_apostrophes(key)
        if key in normalized and normalized[key] != value:
            raise ValueError(f"读音调整存在重复原文：{key}")
        if folded_key in folded_map and folded_map[folded_key] != value:
            raise ValueError(f"读音调整存在重复原文：{key}")
        normalized[key] = value
        folded_map[folded_key] = value
    keys = sorted(folded_map, key=len, reverse=True)
    # Match straight/curly apostrophes equivalently so typing don't matches don’t.
    escaped = [re.escape(key).replace("'", "['\u2019\u2018]") for key in keys]
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(escaped) + r")(?!\w)")
    return normalize_text(pattern.sub(lambda match: folded_map[_fold_apostrophes(match.group(0))], normalize_text(text)))


def make_prompt(item: QuestionItem, adjusted: bool = False, *,
                spoken_text_version: str = SPOKEN_TEXT_VERSION) -> str:
    question = normalize_text(item.question)
    cues = [normalize_text(cue) for cue in item.cues if normalize_text(cue)]
    if cues:
        introduction = "" if _SAY.search(question) else "\nYou should say:"
        question = question + introduction + "\n" + "\n".join(cues)
    return spoken_text(question, item.pronunciations, version=spoken_text_version) if adjusted else question


def inspect_body(text: str, *, item_id: str, line: int, label: str) -> list[ParseIssue]:
    """Locate content that should be corrected instead of accidentally spoken."""
    issues: list[ParseIssue] = []
    for offset, body_line in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n")):
        if _CONTROL.search(body_line):
            issues.append(ParseIssue(line=line + offset, item_id=item_id, message=f"{label}含有不支持的控制字符，请删除后再生成。"))
        if _CJK.search(body_line):
            issues.append(ParseIssue(line=line + offset, item_id=item_id, message=f"{label}中含中文。请移到 Topic 标签或改为英文，避免读入维护说明。"))
        elif _NON_ENGLISH_SCRIPT.search(body_line):
            issues.append(ParseIssue(line=line + offset, item_id=item_id, message=f"{label}含有非英文字符或表情符号，请删除或改为英文后再生成。"))
        elif _MAINTENANCE.search(body_line):
            issues.append(ParseIssue(line=line + offset, item_id=item_id, message=f"{label}含待确认或待填写标记，请确认正文后再生成。"))
    return issues


def _counts(prompt: str, answer: str) -> TextCounts:
    prompt_words, answer_words = count_words(prompt), count_words(answer)
    # This newline is also used in the exported transcript; no separator is free.
    return TextCounts(prompt_words=prompt_words, answer_words=answer_words,
                      total_words=prompt_words + answer_words,
                      characters=len(normalize_text(prompt + "\n" + answer)))


def _sum_counts(values: Sequence[TextCounts]) -> TextCounts:
    return TextCounts(**{key: sum(getattr(value, key) for value in values)
                         for key in ("prompt_words", "answer_words", "total_words", "characters")})


def evaluate_limits(items: Sequence[QuestionItem], edition: str = "trial", mode: str = "auto", *,
                    spoken_text_version: str = SPOKEN_TEXT_VERSION) -> LimitReport:
    """Validate BOTH displayed text and actual synthesized text on the backend."""
    if edition not in {"trial", "full"}:
        raise ValueError("edition 必须为 trial 或 full。")
    if mode not in {"auto", "qa", "questions"}:
        raise ValueError("mode 必须为 auto、qa 或 questions。")
    if spoken_text_version not in SUPPORTED_SPOKEN_TEXT_VERSIONS:
        raise ValueError("不支持的朗读文本规则版本。")
    report = LimitReport(edition=edition)
    if not items:
        report.issues.append(ParseIssue(line=0, message="请至少选择一道问答。"))
        return report
    item_cap = TRIAL_LIMITS["items"] if edition == "trial" else FULL_ITEM_LIMIT
    if len(items) > item_cap:
        report.issues.append(ParseIssue(line=0, message=f"本次有 {len(items)} 题，上限为 {item_cap} 题，超出 {len(items) - item_cap} 题。"))
    identifiers: set[str] = set()
    settings = GenerationSettings(mode=mode)
    for item in items:
        item_mode = effective_settings(item, settings).mode
        question_line = item.source_lines.get("question", 0)
        answer_line = item.source_lines.get("answer", question_line)
        if not item.id or item.id in identifiers:
            report.issues.append(ParseIssue(line=question_line, item_id=item.id, message="题目编号不能为空或重复。"))
        identifiers.add(item.id)
        question = normalize_text(item.question)
        answer = normalize_text(item.answer) if item_mode == "qa" else ""
        if not question:
            report.issues.append(ParseIssue(line=question_line, item_id=item.id, message="问题 Q 不能为空。"))
        elif not count_words(question):
            report.issues.append(ParseIssue(line=question_line, item_id=item.id, message="问题 Q 没有可朗读的单词，请填写英文问题。"))
        if item_mode == "qa" and not answer:
            report.issues.append(ParseIssue(line=answer_line, item_id=item.id, message="答案 A 不能为空。"))
        elif item_mode == "qa" and not count_words(answer):
            report.issues.append(ParseIssue(line=answer_line, item_id=item.id, message="答案 A 没有可朗读的单词，请填写英文答案。"))
        report.issues.extend(inspect_body(question, item_id=item.id, line=item.source_lines.get("question_body", question_line), label="问题"))
        if item_mode == "qa":
            report.issues.extend(inspect_body(answer, item_id=item.id, line=item.source_lines.get("answer_body", answer_line), label="答案"))
        for index, cue in enumerate(item.cues):
            if not normalize_text(cue):
                report.issues.append(ParseIssue(line=item.source_lines.get("cues", question_line), item_id=item.id, message=f"第 {index + 1} 个提示点为空，请填写或删除。"))
            elif not count_words(cue):
                report.issues.append(ParseIssue(line=item.source_lines.get(f"cue_{index}", item.source_lines.get("cues", question_line)), item_id=item.id, message=f"第 {index + 1} 个提示点没有可朗读的单词，请填写或删除。"))
            report.issues.extend(inspect_body(cue, item_id=item.id, line=item.source_lines.get(f"cue_{index}", item.source_lines.get("cues", question_line)), label="提示点"))
        original_prompt = make_prompt(item)
        try:
            adjusted_prompt = make_prompt(item, adjusted=True, spoken_text_version=spoken_text_version)
            adjusted_answer = spoken_text(answer, item.pronunciations, version=spoken_text_version) if item_mode == "qa" else ""
        except ValueError as error:
            report.issues.append(ParseIssue(line=question_line, item_id=item.id, message=str(error)))
            adjusted_prompt, adjusted_answer = original_prompt, answer
        # Replacements may introduce non-English notes or placeholders as well.
        if adjusted_prompt != original_prompt:
            if not count_words(adjusted_prompt):
                report.issues.append(ParseIssue(line=question_line, item_id=item.id, message="调整后的问题没有可朗读的单词，请检查读音调整。"))
            report.issues.extend(inspect_body(adjusted_prompt, item_id=item.id, line=question_line, label="调整后的问题与提示点"))
        if adjusted_answer != answer:
            if item_mode == "qa" and not count_words(adjusted_answer):
                report.issues.append(ParseIssue(line=answer_line, item_id=item.id, message="调整后的答案没有可朗读的单词，请检查读音调整。"))
            report.issues.extend(inspect_body(adjusted_answer, item_id=item.id, line=answer_line, label="调整后的答案"))
        usage = ItemUsage(item_id=item.id, original=_counts(original_prompt, answer), adjusted=_counts(adjusted_prompt, adjusted_answer))
        report.per_item.append(usage)
        if edition == "trial":
            for name, counts in (("原文", usage.original), ("读音调整后", usage.adjusted)):
                for field, label, source_line in (("prompt_words", "问题和提示点", question_line), ("answer_words", "答案", answer_line)):
                    actual, maximum = getattr(counts, field), TRIAL_LIMITS[field]
                    if actual > maximum:
                        report.issues.append(ParseIssue(line=source_line, item_id=item.id, message=f"{name}{label}有 {actual} 词，上限 {maximum} 词，超出 {actual - maximum} 词。"))
    report.totals = TextVariants(original=_sum_counts([item.original for item in report.per_item]), adjusted=_sum_counts([item.adjusted for item in report.per_item]))
    if edition == "trial":
        for name, counts in (("原文", report.totals.original), ("读音调整后", report.totals.adjusted)):
            for field, unit in (("total_words", "词"), ("characters", "字符")):
                actual, maximum = getattr(counts, field), TRIAL_LIMITS[field]
                if actual > maximum:
                    report.issues.append(ParseIssue(line=0, message=f"本次{name}共 {actual} {unit}，上限 {maximum} {unit}，超出 {actual - maximum} {unit}。"))
    return report


def validate_project_items(items: Sequence[QuestionItem]) -> LimitReport:
    """Validate saved project structure, independently of generation allowance.

    Draft answers may be empty or contain unready content. Only selected spoken
    content goes through evaluate_limits before generation and export.
    """
    report = LimitReport(edition="full")
    if not items:
        report.issues.append(ParseIssue(line=1, message="请至少填写一道题目。"))
    if len(items) > FULL_ITEM_LIMIT:
        report.issues.append(ParseIssue(line=1, message="每个项目最多保存 1000 题，请拆分项目。"))
    # Deferred to avoid a module import cycle; use exactly the exported grammar.
    from .parser import serialize_items
    if len(serialize_items(items)) > PROJECT_CHARACTER_LIMIT:
        report.issues.append(ParseIssue(line=1, message="TXT 文件过大，请拆分为不超过 200 万字符的项目。"))
    seen = set()
    for item in items:
        line = item.source_lines.get("question", 0)
        report.per_item.append(ItemUsage(item_id=item.id))
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item.id) or item.id in seen:
            report.issues.append(ParseIssue(line=line, item_id=item.id, message="题目编号重复或无效。"))
        seen.add(item.id)
        if not normalize_text(item.question):
            report.issues.append(ParseIssue(line=line, item_id=item.id, message="Q: 后缺少问题，请填写英文问题。"))
        if "\n" in item.topic or "\r" in item.topic:
            report.issues.append(ParseIssue(line=line, item_id=item.id, message="话题名称只能填写一行。"))
        for cue in item.cues:
            if not normalize_text(cue):
                report.issues.append(ParseIssue(line=item.source_lines.get("cues", line), item_id=item.id,
                                               message="提示点不能为空，请填写或删除。"))
        for field, body in (("问题", item.question), ("答案", item.answer), ("提示点", "\n".join(item.cues))):
            if _RESERVED.search(body):
                report.issues.append(ParseIssue(line=line, item_id=item.id,
                    message=f"{field}正文含有行首格式标签，请核对 Q:、A:、Topic:、Part:、Cues: 的归属。"))
    return report


def readiness(items: Sequence[QuestionItem], edition: str = "trial", mode: str = "auto") -> dict:
    """Describe ready/pending selections; this does not authorize a job/export."""
    if edition not in {"trial", "full"} or mode not in {"auto", "qa", "questions"}:
        raise ValueError("版本或录音模式无效。")
    ready_ids, suggested_ids, chosen, issues = [], [], [], []
    item_issues = {}
    item_usage = {}
    pending = [item.id for item in items if not item.answer.strip()]
    pending_set = set(pending)
    for item in items:
        report = evaluate_limits([item], edition, mode)
        if report.per_item:
            item_usage[item.id] = report.per_item[0].model_dump()
        if report.valid:
            ready_ids.append(item.id)
            if edition == "full" or (len(chosen) < TRIAL_LIMITS["items"] and
                                     evaluate_limits([*chosen, item], edition, mode).valid):
                chosen.append(item)
                suggested_ids.append(item.id)
        else:
            item_issues[item.id] = [issue.model_dump() for issue in report.issues]
            # An intentional empty A is a visible pending state, not 588 errors.
            issues.extend(issue.model_dump() for issue in report.issues
                          if not (item.id in pending_set and issue.message == "答案 A 不能为空。"))
    question_only = [{"id": item.id, "line": item.source_lines.get("question", 0),
                      "question": item.question, "topic": item.topic}
                     for item in items if item.id in pending_set]
    return {"pending_answer_ids": pending, "pending_answer_count": len(pending),
            "qa_count": len(items) - len(pending), "question_only_count": len(pending),
            "question_only_summary": {"count": len(question_only), "items": question_only},
            "ready_ids": ready_ids, "ready_count": len(ready_ids),
            "suggested_ids": suggested_ids, "suggested_count": len(suggested_ids),
            "content_issues": issues, "item_issues": item_issues,
            "item_usage": item_usage, "spoken_text_version": SPOKEN_TEXT_VERSION}
