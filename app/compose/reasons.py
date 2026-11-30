"""추천 이유 검사 (`sanitize_reasons`, PRD 3.5, TRD 5.6).

장소마다의 추천 이유(`reason`)와 코스 제목·요약을 검사한다.

- 길이 한도(`REASON_MAX_CHARS`·`SUMMARY_MAX_CHARS`·`TITLE_MAX_CHARS`)를 넘거나, 비었거나,
  금지 표현(`config/reason_rules.json`)이 있으면 그 문장만 기본 문장으로 바꾼다. 코스는 그대로다.
- 추천 이유의 기본 문장은 `"{분류} · {동행}에게 추천"`, 제목·요약의 기본 문장은 코스 성격
  (`config/course_themes.json`)의 것이다.
- 결과에는 바꾼 곳과 이유(길이 초과·빈 문장·금지 표현 이름)만 남긴다. 원문은 남기지 않는다
  (CLAUDE.md: 응답 원문 저장 금지). 바꾼 수는 `ai_call_logs.violations_json`에 쓴다 (TRD 5.6).
"""

import json
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator
from pydantic.alias_generators import to_camel

from app.compose.themes import CourseThemes, load_themes
from app.contract import Candidate, Course
from app.contract.models import Companion

RULES_PATH = Path(__file__).resolve().parents[2] / "config" / "reason_rules.json"

_COMPANIONS: tuple[str, ...] = get_args(Companion)


class _ConfigModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, frozen=True, extra="ignore")


class ForbiddenRule(_ConfigModel):
    label: str = Field(min_length=1)
    """결과·로그에 남기는 이름."""
    pattern: str = Field(min_length=1)
    """정규식 (Python `re`)."""

    @field_validator("pattern")
    @classmethod
    def _check_pattern(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as error:
            raise ValueError(f"잘못된 정규식: {error}") from error
        return value


class ReasonRules(_ConfigModel):
    """`config/reason_rules.json`."""

    forbidden: list[ForbiddenRule]
    default_reason: str = Field(min_length=1)
    """`{category}`는 후보의 소분류 이름, `{companion}`은 동행 라벨."""
    default_reason_no_category: str = Field(min_length=1)
    companion_labels: dict[str, str]

    _compiled: list[tuple[str, re.Pattern[str]]] = PrivateAttr(default_factory=list)

    @model_validator(mode="after")
    def _check_companions(self) -> Self:
        missing = [c for c in _COMPANIONS if c not in self.companion_labels]
        if missing:
            raise ValueError(f"companionLabels에 없는 동행: {missing}")
        return self

    def model_post_init(self, context: object, /) -> None:
        self._compiled = [(rule.label, re.compile(rule.pattern)) for rule in self.forbidden]

    def forbidden_label(self, text: str) -> str | None:
        """`text`에 걸린 첫 금지 표현의 이름. 없으면 `None`."""
        for label, pattern in self._compiled:
            if pattern.search(text):
                return label
        return None

    def default_reason_for(self, candidate: Candidate | None, companion: Companion) -> str:
        label = self.companion_labels[companion]
        if candidate is not None and candidate.category:
            return self.default_reason.format(category=candidate.category, companion=label)
        return self.default_reason_no_category.format(companion=label)


@lru_cache
def load_reason_rules(path: Path = RULES_PATH) -> ReasonRules:
    return ReasonRules.model_validate(json.loads(path.read_text(encoding="utf-8")))


class Cause(StrEnum):
    TOO_LONG = "too_long"
    """길이 한도 초과."""
    EMPTY = "empty"
    """빈 문장(공백만)."""
    FORBIDDEN = "forbidden"
    """금지 표현."""


TextField = Literal["title", "summary", "reason"]


@dataclass(frozen=True)
class ReasonFix:
    """기본 문장으로 바꾼 곳 하나. 원문은 담지 않는다."""

    course_number: int
    """1부터."""
    field: TextField
    cause: Cause
    label: str | None = None
    """금지 표현이면 그 이름(`reason_rules.json`의 `label`)."""
    day_number: int | None = None
    """`reason`일 때만."""
    content_id: int | None = None
    """`reason`일 때만."""


@dataclass(frozen=True)
class ReasonResult:
    courses: list[Course]
    fixes: list[ReasonFix] = field(default_factory=list)

    @property
    def replaced(self) -> int:
        """바꾼 문장 수."""
        return len(self.fixes)

    def counts(self) -> dict[str, int]:
        """이유별 바꾼 수 (`too_long`·`empty`·`forbidden`)."""
        return dict(Counter(fix.cause.value for fix in self.fixes))


def check_text(text: str, max_chars: int, rules: ReasonRules) -> tuple[Cause, str | None] | None:
    """문장이 기준을 어기면 (이유, 금지 표현 이름), 지키면 `None`."""
    if not text.strip():
        return Cause.EMPTY, None
    if len(text) > max_chars:
        return Cause.TOO_LONG, None
    label = rules.forbidden_label(text)
    if label is not None:
        return Cause.FORBIDDEN, label
    return None


def sanitize_reasons(
    courses: Sequence[Course],
    candidates: Sequence[Candidate],
    *,
    companion: Companion,
    reason_max_chars: int = 40,
    summary_max_chars: int = 60,
    title_max_chars: int = 20,
    rules: ReasonRules | None = None,
    themes: CourseThemes | None = None,
) -> ReasonResult:
    """기준을 어긴 추천 이유·제목·요약만 기본 문장으로 바꾼 새 코스 목록을 돌려준다.

    입력 코스는 바꾸지 않는다. 기본 문장도 길이 한도를 넘으면 한도에서 자른다.
    """
    rules = rules or load_reason_rules()
    themes = themes or load_themes()
    by_id: dict[int, Candidate] = {}
    for c in candidates:
        by_id.setdefault(c.content_id, c)

    fixes: list[ReasonFix] = []
    result: list[Course] = []
    for index, original in enumerate(courses):
        course = original.model_copy(deep=True)
        number = index + 1
        theme = themes.for_course(index)

        problem = check_text(course.title, title_max_chars, rules)
        if problem is not None:
            course.title = theme.title[:title_max_chars]
            fixes.append(ReasonFix(number, "title", problem[0], problem[1]))
        problem = check_text(course.summary, summary_max_chars, rules)
        if problem is not None:
            course.summary = theme.summary[:summary_max_chars]
            fixes.append(ReasonFix(number, "summary", problem[0], problem[1]))

        for day in course.days:
            for item in day.items:
                problem = check_text(item.reason, reason_max_chars, rules)
                if problem is None:
                    continue
                default = rules.default_reason_for(by_id.get(item.content_id), companion)
                item.reason = default[:reason_max_chars]
                fixes.append(
                    ReasonFix(
                        number,
                        "reason",
                        problem[0],
                        problem[1],
                        day_number=day.day_number,
                        content_id=item.content_id,
                    )
                )
        result.append(course)
    return ReasonResult(courses=result, fixes=fixes)
