"""자체 점검·보정(T3-4) 측정: 무작위 요청과 일부러 깨진 코스로 보정 전·후를 비교한다.

    uv run python -m scripts.measure_repair --requests 2000 --seed 1

사례는 `tests/compose/cases.py`가 만든다 (하루 장소 수는 Spring 값, 1–4일, 아이 동반 포함).

출력
- 대표 지표: 첫 검증 통과율 (코스별, 응답 3코스별). 보정 전 → 보정 후.
- 보정 시간 p50·p95 (코스 하나): 전체, 일수·하루 장소 수별, 기준 조건
  (4일·하루 4–5곳·후보 41곳, 리뷰 기준)
- 참고: 위반 종류별 보정 전·후 수

테스트가 아니다. 결과는 PR 본문에 적는다.
"""

import argparse
import random
import statistics
import time
from collections import Counter, defaultdict
from typing import Any

from app.compose.repair import repair
from app.config import get_settings
from app.contract import AiCourseRequest, AiCourseResponse, Course
from app.rules import ViolationKind, validate
from tests.compose.cases import random_case

BENCH = {"days": 4, "pace": "packed", "companion": "couple", "pool_size": 41}
"""기준 조건: 4일·하루 4–5곳·후보 41곳."""


def _percent(part: int, whole: int) -> str:
    return "-" if whole == 0 else f"{100 * part / whole:.1f}%"


def _p(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * q))]


def _timing(values: list[float]) -> str:
    median = statistics.median(values)
    return f"p50 {median:.1f}ms, p95 {_p(values, 0.95):.1f}ms, max {max(values):.1f}ms"


class _Tally:
    def __init__(self) -> None:
        self.courses = 0
        self.responses = 0
        self.course_ok_before = 0
        self.course_ok_after = 0
        self.response_ok_before = 0
        self.response_ok_after = 0
        self.never_worse = 0
        self.required_kept = 0
        self.before_kinds: Counter[ViolationKind] = Counter()
        self.after_kinds: Counter[ViolationKind] = Counter()
        self.latencies: list[float] = []
        self.by_shape: dict[str, list[float]] = defaultdict(list)

    def run(self, req: AiCourseRequest, originals: list[Course], budget_ms: float) -> None:
        required = {c.content_id for c in req.candidates if c.required}
        repaired: list[Course] = []
        shape = (
            f"{req.conditions.days()}일·하루 "
            f"{req.rules.places_per_day.min}–{req.rules.places_per_day.max}곳"
        )
        for index, course in enumerate(originals):
            started = time.perf_counter()
            result = repair(req, course, index, budget_ms=budget_ms)
            elapsed = (time.perf_counter() - started) * 1000
            self.latencies.append(elapsed)
            self.by_shape[shape].append(elapsed)
            repaired.append(result.course)
            self.courses += 1
            self.course_ok_before += not result.violations_before
            self.course_ok_after += not result.violations_after
            self.before_kinds.update(v.kind for v in result.violations_before)
            self.after_kinds.update(v.kind for v in result.violations_after)
            self.never_worse += len(result.violations_after) <= len(result.violations_before)
            in_original = {i.content_id for d in course.days for i in d.items}
            in_result = {i.content_id for d in result.course.days for i in d.items}
            self.required_kept += (required & in_original) <= in_result
        self.responses += 1
        self.response_ok_before += not validate(req, AiCourseResponse(courses=originals))
        self.response_ok_after += not validate(req, AiCourseResponse(courses=repaired))


def _measure(count: int, seed: int, budget_ms: float, **fixed: Any) -> _Tally:
    rng = random.Random(seed)
    tally = _Tally()
    for n in range(count):
        req, courses = random_case(rng, n + 1, **fixed)
        tally.run(req, courses, budget_ms)
    return tally


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--requests", type=int, default=2000)
    parser.add_argument("--bench-requests", type=int, default=300)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--budget-ms", type=float, default=get_settings().repair_budget_ms)
    args = parser.parse_args()

    t = _measure(args.requests, args.seed, args.budget_ms)
    print(
        f"요청 {args.requests}건, 코스 {t.courses}개 "
        f"(seed {args.seed}, 시간 상한 {args.budget_ms:g}ms)"
    )
    print()
    print("## 첫 검증 통과율 (보정 전 → 보정 후)")
    print(
        f"- 코스별: {_percent(t.course_ok_before, t.courses)} → "
        f"{_percent(t.course_ok_after, t.courses)}"
    )
    print(
        f"- 응답(3코스)별: {_percent(t.response_ok_before, t.responses)} → "
        f"{_percent(t.response_ok_after, t.responses)}"
    )
    print(f"- 위반 수가 늘지 않은 코스: {_percent(t.never_worse, t.courses)}")
    print(f"- 원래 있던 꼭 포함 장소를 지킨 코스: {_percent(t.required_kept, t.courses)}")
    print()
    print("## 보정 시간 (코스 하나)")
    print(f"- 전체: {_timing(t.latencies)}")
    for shape in sorted(t.by_shape):
        values = t.by_shape[shape]
        print(f"- {shape} ({len(values)}개): {_timing(values)}")
    bench = _measure(args.bench_requests, args.seed + 1, args.budget_ms, **BENCH)
    print(
        f"- 기준 조건 4일·하루 4–5곳·후보 41곳 ({bench.courses}개): {_timing(bench.latencies)}, "
        f"코스별 통과율 {_percent(bench.course_ok_before, bench.courses)} → "
        f"{_percent(bench.course_ok_after, bench.courses)}"
    )
    print()
    print("## 참고: 위반 종류별 수")
    print("| 위반 종류 | 보정 전 | 보정 후 |")
    print("|---|---:|---:|")
    for kind in ViolationKind:
        before, after = t.before_kinds[kind], t.after_kinds[kind]
        if before or after:
            print(f"| {kind.value} | {before} | {after} |")


if __name__ == "__main__":
    main()
