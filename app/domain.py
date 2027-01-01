"""Shared, JSON-safe data contracts for the local audio maker."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class QuestionItem(ContractModel):
    id: str
    topic: str = "未分组"
    part: Literal[1, 2, 3] | None = None
    question: str
    cues: list[str] = Field(default_factory=list)
    answer: str
    pronunciations: dict[str, str] = Field(default_factory=dict)
    source_lines: dict[str, int] = Field(default_factory=dict)


class UnansweredPauseSeconds(ContractModel):
    part1: Annotated[int, Field(strict=True, ge=0, le=600)] = 0
    part2: Annotated[int, Field(strict=True, ge=0, le=600)] = 0
    part3: Annotated[int, Field(strict=True, ge=0, le=600)] = 0
    unclassified: Annotated[int, Field(strict=True, ge=0, le=600)] = 0


class GenerationSettings(ContractModel):
    # Explicit modes are retained only to interpret historical audio records.
    mode: Literal["auto", "qa", "questions"] = "auto"
    question_voice: Literal["af_heart", "am_michael"] = "af_heart"
    answer_voice: Literal["af_heart", "am_michael"] = "am_michael"
    speed: Literal[0.9, 1.0, 1.1] = 1.0
    pause_seconds: Literal[1, 3, 5] = 1
    unanswered_pause_seconds: UnansweredPauseSeconds = Field(default_factory=UnansweredPauseSeconds)


class ExportOptions(ContractModel):
    include_full: Annotated[bool, Field(strict=True)] = False
    include_segments: Annotated[bool, Field(strict=True)] = True

    @model_validator(mode="after")
    def require_output(self):
        if not self.include_full and not self.include_segments:
            raise ValueError("请至少选择完整录音或分段录音。")
        return self

    @classmethod
    def legacy(cls):
        return cls(include_full=True, include_segments=False)


def project_export_options(project: dict) -> ExportOptions:
    """Missing settings describe legacy projects, not the new-project default."""
    value = project.get("export_options")
    return ExportOptions.legacy() if value is None else ExportOptions.model_validate(value)


def effective_settings(item: QuestionItem, settings: GenerationSettings | dict) -> GenerationSettings:
    """Resolve automatic playback for one item; preserve explicit legacy meaning."""
    settings = GenerationSettings.model_validate(settings) if isinstance(settings, dict) else settings
    if settings.mode != "auto":
        return settings
    mode = "qa" if item.answer.strip() else "questions"
    return settings.model_copy(update={"mode": mode})


def unanswered_wait_seconds(item: QuestionItem, settings: GenerationSettings | dict) -> int:
    """Select an unanswered item's wait using its explicit Part, never its text."""
    settings = effective_settings(item, settings)
    if settings.mode != "questions":
        return 0
    key = f"part{item.part}" if item.part in (1, 2, 3) else "unclassified"
    return getattr(settings.unanswered_pause_seconds, key)


class ParseIssue(ContractModel):
    line: int = Field(ge=0)
    message: str
    severity: Literal["error", "warning"] = "error"
    item_id: str | None = None


class ParseResult(ContractModel):
    items: list[QuestionItem] = Field(default_factory=list)
    issues: list[ParseIssue] = Field(default_factory=list)
    content_issues: list[ParseIssue] = Field(default_factory=list)

    @computed_field
    @property
    def valid(self) -> bool:
        return bool(self.items) and not any(issue.severity == "error" for issue in self.issues)


class TextCounts(ContractModel):
    prompt_words: int = 0
    answer_words: int = 0
    total_words: int = 0
    characters: int = 0


class TextVariants(ContractModel):
    original: TextCounts = Field(default_factory=TextCounts)
    adjusted: TextCounts = Field(default_factory=TextCounts)


class ItemUsage(TextVariants):
    item_id: str


class LimitReport(ContractModel):
    edition: Literal["trial", "full"]
    totals: TextVariants = Field(default_factory=TextVariants)
    per_item: list[ItemUsage] = Field(default_factory=list)
    issues: list[ParseIssue] = Field(default_factory=list)

    @computed_field
    @property
    def valid(self) -> bool:
        return bool(self.per_item) and not any(issue.severity == "error" for issue in self.issues)
