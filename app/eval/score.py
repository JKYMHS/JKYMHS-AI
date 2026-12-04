"""평가 채점과 집계 (TRD 9).

통과는 돌려줄 응답에 `app.rules.validate`(Spring `CourseValidator`)의 위반이 없는 것이다.
통과율의 분모는 Spring이 AI를 부르고 후보로 규칙을 지킬 수 있는 요청이며, 생성 실패를 포함한다.
출력에는 장소 ID·위반 문장·개수만 담는다. 출발지 좌표는 넣지 않는다 (TRD 8).
"""

import math
import statistics
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.compose.diversify import pair_overlaps
from app.compose.nearest import load_texts, plan
from app.compose.pipeline import ComposeResult
from app.eval.builder import Case
from app.llm.call_log import CallLogEntry
from app.rules import validate

# 모델별 100만 토큰 단가(USD): 입력, 출력, 캐시 쓰기(5분), 캐시 읽기. 2026-12 기준.
_PRICES = {"claude-sonnet-5-5": (2.0, 10.0, 2.5, 0.10)}


@dataclass(frozen=True, slots=True)
class Outcome:
    sido: str
    label: str
    fillable: bool
    skipped: bool = False
    """Spring이 AI를 부르지 않는 요청."""
    error: str | None = None
    """생성 실패의 코드."""
    violations: list[str] = field(default_factory=list)
    """돌려준 응답의 위반."""
    before: int = 0
    """보정 전 위반 수."""
    overlap: float | None = None
    reasons_replaced: int | None = None
    seconds: float | None = None

    @property
    def passed(self) -> bool:
        return not self.skipped and self.error is None and not self.violations

    @property
    def counted(self) -> bool:
        """통과율의 분모에 드는지."""
        return self.fillable and not self.skipped


def _label(case: Case) -> str:
    request = case.request
    c = request.conditions
    area = case.area if case.area == case.sido else f"{case.sido} {case.area}"
    required = sum(x.required for x in request.candidates)
    return (
        f"#{request.request_id} {area} · {c.days()}일 · {c.companion} {c.pace}"
        f" · 후보 {len(request.candidates)}곳 · 꼭 포함 {required}"
    )


def score_skipped(case: Case) -> Outcome:
    return Outcome(case.sido, _label(case), case.fillable, skipped=True)


def score_failure(case: Case, error: str, *, seconds: float) -> Outcome:
    return Outcome(case.sido, _label(case), case.fillable, error=error, seconds=seconds)


def score_result(case: Case, result: ComposeResult, *, seconds: float) -> Outcome:
    return Outcome(
        case.sido,
        _label(case),
        case.fillable,
        violations=validate(case.request, result.response),
        before=len(result.violations),
        overlap=result.overlap_max,
        reasons_replaced=result.reasons_replaced,
        seconds=seconds,
    )


def score_dry_run(case: Case) -> Outcome:
    """LLM 없이 `nearest.plan`으로 만든 코스를 채점한다. 보정이 없어 보정 전 위반도 같다."""
    response = plan(case.request, load_texts())
    violations = validate(case.request, response)
    required = {c.content_id for c in case.request.candidates if c.required}
    overlaps = pair_overlaps(response.courses, required)
    return Outcome(
        case.sido,
        _label(case),
        case.fillable,
        violations=violations,
        before=len(violations),
        overlap=max((value for _, _, value in overlaps), default=0.0),
    )


def percentile(values: Sequence[float], q: float) -> float:
    """가장 가까운 순위(nearest rank) 백분위수."""
    ordered = sorted(values)
    return ordered[max(math.ceil(round(q * len(ordered), 9)) - 1, 0)]


_COLUMNS = (
    "지역",
    "요청",
    "통과",
    "후보 부족",
    "AI 미호출",
    "실패",
    "보정 전 위반",
    "겹침 평균/최대",
    "이유 대체",
    "중앙값(초)",
    "p95(초)",
)


def _row(name: str, outcomes: Sequence[Outcome]) -> str:
    counted = [o for o in outcomes if o.counted]
    passed = sum(o.passed for o in counted)
    rate = f"{passed}/{len(counted)} ({passed / len(counted):.0%})" if counted else "-"
    overlaps = [o.overlap for o in outcomes if o.overlap is not None]
    replaced = [o.reasons_replaced for o in outcomes if o.reasons_replaced is not None]
    seconds = [o.seconds for o in outcomes if o.seconds is not None]
    cells = [
        name,
        len(outcomes),
        rate,
        sum(not o.fillable and not o.skipped for o in outcomes),
        sum(o.skipped for o in outcomes),
        sum(o.error is not None for o in outcomes),
        sum(o.before for o in outcomes),
        f"{statistics.mean(overlaps):.2f}/{max(overlaps):.2f}" if overlaps else "-",
        sum(replaced) if replaced else "-",
        f"{statistics.median(seconds):.1f}" if seconds else "-",
        f"{percentile(seconds, 0.95):.1f}" if seconds else "-",
    ]
    return "| " + " | ".join(map(str, cells)) + " |"


def _problems(outcomes: Sequence[Outcome]) -> list[str]:
    lines: list[str] = []
    for outcome in outcomes:
        if outcome.passed:
            continue
        notes = []
        if outcome.skipped:
            notes.append("AI 미호출(후보가 하루 2곳 미만)")
        elif not outcome.fillable:
            notes.append("후보 부족")
        if outcome.error is not None:
            notes.append(f"실패 {outcome.error}")
        lines.append(f"- {outcome.label}" + (f" [{', '.join(notes)}]" if notes else ""))
        lines += [f"    - {violation}" for violation in outcome.violations]
    return lines


def _usage(entries: Sequence[CallLogEntry]) -> list[str]:
    if not entries:
        return ["LLM 호출 없음"]
    results = Counter(e.outcome.value for e in entries)
    summary = ", ".join(f"{name} {count}" for name, count in sorted(results.items()))
    fields = ("prompt_tokens", "cache_creation_tokens", "cache_read_tokens", "output_tokens")
    prompt, write, read, output = (sum(getattr(e, f) or 0 for e in entries) for f in fields)
    cost = 0.0
    unknown_model = missing = 0
    for e in entries:
        if e.prompt_tokens is None:
            missing += 1
        elif e.model not in _PRICES:
            unknown_model += 1
        else:
            price_input, price_output, price_write, price_read = _PRICES[e.model]
            cost += (
                e.prompt_tokens * price_input
                + (e.output_tokens or 0) * price_output
                + (e.cache_creation_tokens or 0) * price_write
                + (e.cache_read_tokens or 0) * price_read
            ) / 1_000_000
    lines = [
        f"호출 {len(entries)}건 ({summary})",
        f"토큰: 입력 {prompt:,}, 캐시 쓰기 {write:,}, 캐시 읽기 {read:,}, 출력 {output:,}",
        f"예상 비용: ${cost:.2f}",
    ]
    if missing:
        lines.append(f"  비용에서 빠짐: 토큰 정보가 없는 호출 {missing}건 (시간 초과·오류)")
    if unknown_model:
        lines.append(f"  비용에서 빠짐: 단가를 모르는 모델의 호출 {unknown_model}건")
    return lines


def format_report(outcomes: Sequence[Outcome], entries: Sequence[CallLogEntry]) -> str:
    """지역별 표와 합계, 통과하지 못한 요청, LLM 사용량."""
    lines = [
        "| " + " | ".join(_COLUMNS) + " |",
        "|" + "---|" * len(_COLUMNS),
    ]
    for sido in sorted({o.sido for o in outcomes}):
        lines.append(_row(sido, [o for o in outcomes if o.sido == sido]))
    lines.append(_row("합계", outcomes))
    problems = _problems(outcomes)
    if problems:
        lines += ["", "통과하지 못한 요청", *problems]
    lines += ["", *_usage(entries)]
    return "\n".join(lines)
