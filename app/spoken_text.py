"""Versioned, speech-only reading of explicitly supported English alternatives.

The source document and subtitle text never pass through this module.  Literal
pronunciation rules remain the user's final override; generated text is not
processed again.
"""
from __future__ import annotations

from collections.abc import Mapping
import re

SPOKEN_TEXT_VERSION = "spoken-v2"
SLASH_OPTIONS_V1_VERSION = "slash-options-v1"
LEGACY_SPOKEN_TEXT_VERSION = "legacy"
SUPPORTED_SPOKEN_TEXT_VERSIONS = (LEGACY_SPOKEN_TEXT_VERSION, SLASH_OPTIONS_V1_VERSION, SPOKEN_TEXT_VERSION)

# Closed groups avoid interpreting arbitrary slashes, technical abbreviations,
# units or number formats.  Permutations preserve the source option order.
_GROUPS = frozenset(frozenset(group.split("/")) for group in (
    "him/her", "he/she", "his/her", "himself/herself", "movie/film", "movies/films",
    "shop/store/company", "goal/ambition", "goals/ambitions", "message/email",
    "story/book", "stories/books", "occasions/events", "event/occasion",
    "cooked/made", "like/dislike", "saw/heard", "work/study",
))
_OPTIONS = re.compile(r"(?<![\w/\\~])[A-Za-z]+(?:[^\S\r\n]*/[^\S\r\n]*[A-Za-z]+)+(?![\w/\\])")
_PROTECTED = tuple(re.compile(pattern, flags) for pattern, flags in (
    (r"```[\s\S]*?```|`[^`\r\n]*`", 0),
    (r"\b[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"']+|\bwww\.[^\s<>\"']+", re.IGNORECASE),
    (r"\bfile:[^\s<>\"']+", re.IGNORECASE),
    (r'"[A-Za-z]:[^"\r\n]*"|\'[A-Za-z]:[^\'\r\n]*\'|\b[A-Za-z]:[^\s<>\"\']+', 0),
    (r"(?<!\w)(?:\\\\|[\\/]|\.{1,2}[\\/]|~[\\/])[^\s<>\"']+", 0),
    (r"\b(?:[A-Za-z0-9_-]+\.)+[A-Za-z0-9_-]+/[^\s<>\"']+", 0),
))
_TOKENS = re.compile(r"\S+")
_FILE_COMPONENT = re.compile(r"\.[A-Za-z0-9]")

# Natural spoken expansions for common English times & abbreviations that
# phonemizer would otherwise split into choppy pauses.
_SPOKEN_RULES = (
    (re.compile(r"(?<![:\d])\b(0?[1-9]|1[0-2]):00\b(?!:\d)"), lambda m: f"{int(m.group(1))} o'clock"),
    (re.compile(r"(?<![:\d])\b([01]?\d|2[0-3]):([0-5]\d)\b(?!:\d)"),
     lambda m: f"{int(m.group(1))} oh {int(m.group(2))}" if m.group(2).startswith("0") and m.group(2) != "00"
     else (f"{int(m.group(1))} hundred" if m.group(2) == "00" else f"{int(m.group(1))} {m.group(2)}")),
    (re.compile(r"\bMr\.(?=\s+[A-Z])"), lambda _: "Mister"),
    (re.compile(r"\bMrs\.(?=\s+[A-Z])"), lambda _: "Missus"),
    (re.compile(r"\bMs\.(?=\s+[A-Z])"), lambda _: "Miss"),
    (re.compile(r"\bDr\.(?=\s+[A-Z])"), lambda _: "Doctor"),
    (re.compile(r"\bProf\.(?=\s+[A-Z])"), lambda _: "Professor"),
    (re.compile(r"\ba\.m\.(?!\w)", re.IGNORECASE), lambda _: "AM"),
    (re.compile(r"\bp\.m\.(?!\w)", re.IGNORECASE), lambda _: "PM"),
    (re.compile(r"\bU\.S\.A\.(?!\w)"), lambda _: "USA"),
    (re.compile(r"\bU\.S\.(?!\w)"), lambda _: "US"),
    (re.compile(r"\bU\.K\.(?!\w)"), lambda _: "UK"),
    (re.compile(r"\be\.g\.(?!\w)", re.IGNORECASE), lambda _: "for example"),
    (re.compile(r"\bi\.e\.(?!\w)", re.IGNORECASE), lambda _: "that is"),
)


def _manual_spans(text: str, replacements: Mapping[str, str]) -> list[tuple[int, int]]:
    """Locate ranges covered by manual pronunciation rules (apostrophe/case aware)."""
    if not replacements:
        return []
    from .limits import apply_pronunciations, normalize_text
    # Reuse the authoritative validation, including duplicate normalized keys.
    apply_pronunciations("", replacements)
    keys = sorted({normalize_text(key).replace("\u2019", "'").replace("\u2018", "'") for key in replacements},
                  key=len, reverse=True)
    escaped = [re.escape(key).replace("'", "['\u2019\u2018]") for key in keys]
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(escaped) + r")(?!\w)", re.IGNORECASE)
    return [match.span() for match in pattern.finditer(text)]


def _manual_slashes(text: str, replacements: Mapping[str, str]) -> set[int]:
    """Protect slashes covered by the existing longest, literal manual match."""
    return {index for start, stop in _manual_spans(text, replacements)
            for index in range(start, stop) if text[index] == "/"}


def _apply_natural_rules(text: str, protected_spans: list[tuple[int, int]]) -> str:
    """Apply time & abbreviation expansions outside protected/manual spans."""
    if not any(ch in text for ch in (":", ".")):
        return text
    # Split text into untouched protected slices vs transformable slices.
    merged = []
    for start, stop in sorted(protected_spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], stop))
        else:
            merged.append((start, stop))
    out = []
    cursor = 0
    for start, stop in [*merged, (len(text), len(text))]:
        segment = text[cursor:start]
        if segment:
            for pattern, repl in _SPOKEN_RULES:
                segment = pattern.sub(repl, segment)
            out.append(segment)
        if start < stop:
            out.append(text[start:stop])
        cursor = stop
    return "".join(out)


def alternative_spans(text: str) -> list[tuple[int, int]]:
    """Return atomic known-option ranges in the exact supplied string.

    Callers should pass their already-normalized paragraph. This function does
    not normalize or alter positions. Manual pronunciation rules deliberately
    do not hide ranges: splitting ``him / her`` would also prevent a manual
    rule for that complete expression from matching its original text.
    """
    candidates = []
    for match in _OPTIONS.finditer(text):
        words = re.split(r"[^\S\r\n]*/[^\S\r\n]*", match.group())
        group = frozenset(word.lower() for word in words)
        if len(group) != len(words) or group not in _GROUPS:
            continue
        candidates.append(match.span())
    if not candidates:
        return []
    protected = [match.span() for pattern in _PROTECTED for match in pattern.finditer(text)]
    # Scan emails and extension-bearing paths one whitespace-delimited token at
    # a time. Unanchored ``nonspace+ @`` patterns backtrack quadratically on a
    # long ordinary word, even though it cannot contain a supported option.
    for token in _TOKENS.finditer(text):
        value = token.group()
        if "@" in value or (("/" in value or "\\" in value) and _FILE_COMPONENT.search(value)):
            protected.append(token.span())
    spans = []
    for candidate in candidates:
        start, stop = candidate
        if any(left < stop and right > start for left, right in protected):
            continue
        spans.append(candidate)
    return spans


def spoken_text(text: str, replacements: Mapping[str, str] | None = None, *,
                version: str = SPOKEN_TEXT_VERSION) -> str:
    """Prepare actual model input, keeping legacy reading reproducible.

    Whole-expression manual rules protect their slash characters and natural
    expansions. Ordinary word rules are applied after automatic expansion, so
    ``her -> hur`` still produces ``him or hur``. No automatic pass runs on a
    manual target.
    """
    from .limits import apply_pronunciations, normalize_text
    if version not in SUPPORTED_SPOKEN_TEXT_VERSIONS:
        raise ValueError("不支持的朗读文本规则版本。")
    replacements = {} if replacements is None else replacements
    if version == LEGACY_SPOKEN_TEXT_VERSION:
        return apply_pronunciations(text, replacements)
    text = normalize_text(text)
    manual = _manual_slashes(text, replacements)
    automatic: set[int] = set()
    for start, stop in alternative_spans(text):
        automatic.update(index for index in range(start, stop)
                         if text[index] == "/" and index not in manual)
    if automatic:
        text = "".join(" or " if index in automatic else char for index, char in enumerate(text))
    if version == SPOKEN_TEXT_VERSION:
        protected = [match.span() for pattern in _PROTECTED for match in pattern.finditer(text)]
        protected.extend(_manual_spans(text, replacements))
        text = _apply_natural_rules(text, protected)
    return apply_pronunciations(text, replacements)
