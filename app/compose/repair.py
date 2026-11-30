"""자체 점검·보정 (TRD 5.4, T3-4).

코스 하나를 Spring 검증 규칙(TRD 3.4)으로 검사하고, 고칠 수 있는 위반을 고친다.

- 위반 판정은 모두 `app.rules.check_course`(Spring `CourseValidator`를 옮긴 것)로 한다.
  여기서는 "무엇을 바꿔 볼지"만 정하고, 바꾼 코스가 나은지는 다시 검사해서 정한다.
- 보정 순서는 TRD 5.4 표를 따른다.
  1. 후보에 없는 장소·중복 제거
  2. 꼭 포함 누락 삽입: 위반이 가장 적고, 그다음 이동 시간이 가장 적게 느는 자리
  3. 쉬는 요일·축제 기간 밖: 다른 날로 이동 → 비슷한 후보로 교체 → (그래도 안 되면) 제거
  4. 하루 장소 수: 초과는 점수 낮은 장소를 다른 날로 이동하거나 제거, 부족은 가까운 후보 추가
  5. 영업시간 밖: 체류 시간 단축 → 같은 날 순서 교체 → 비슷한 후보로 교체
  6. 아이 동반 20시 초과: 체류 시간 단축 또는 마지막 장소 제거
  앞 단계가 뒤 단계의 위반을 만들 수 있으므로(예: 이동으로 하루 장소 수 초과) 최대 3바퀴 돈다.
- 바꿀 때마다 다시 검사해서, 위반 수가 줄었거나(같으면 하루 장소 수의 어긋남이 줄었거나)
  위반 수를 늘리지 않고 노린 위반을 없앤 경우에만 채택한다. 단계가 끝난 뒤에도 위반 수가
  늘었으면 그 단계를 통째로 되돌린다. 그래서 보정 후 위반 수는 보정 전보다 늘지 않는다.
  (예외: `dayNumber`가 어긋난 코스는 Spring이 그 코스의 다른 검사를 건너뛰므로, 날짜 모양을
  맞추면 숨어 있던 위반이 드러나 수가 늘 수 있다.)
- 꼭 포함 장소는 제거하지 않는다 (같은 코스에 두 번 들어간 것의 뒤쪽만 지운다).
- 못 고친 위반은 남긴 채 돌려준다. Spring이 그 목록으로 재요청한다. 예외를 던지지 않는다.
- 시간 상한(`budget_ms`, 설정 `REPAIR_BUDGET_MS`)을 넘기면 그때까지 가장 좋은 코스를 돌려준다.
  TRD 5.7의 자체 점검·보정·겹침·이유 전체 예산(목표 0.1초, 상한 0.5초) 안에 들기 위해서다.
  검사는 `CourseChecker`로 한다. 검사 문맥을 한 번만 만들고, 바뀐 날만 다시 계산한다.

출발지 좌표는 거리 계산에만 쓰고 로그·결과에 넣지 않는다 (TRD 8).
"""

import itertools
import json
import logging
import math
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.compose.nearest import is_open_on
from app.config import get_settings
from app.contract import AiCourseRequest, Candidate, Course, Day, Item
from app.rules import CourseChecker, Violation, ViolationKind, check_course

__all__ = ["RepairKind", "RepairResult", "RepairTexts", "load_texts", "repair"]

logger = logging.getLogger(__name__)

TEXTS_PATH = Path(__file__).resolve().parents[2] / "config" / "repair.json"

_MAX_ROUNDS = 3
_SHORTEN_DELTAS = (10, 20, 30, 40, 60, 90, 120, 180, 240)
"""체류 시간을 줄여 볼 폭(분)."""
_SIMILAR_LIMIT = 6
"""교체·추가할 때 검사해 볼 후보 수 (가까운 순)."""
_FILL_LIMIT = 6
_PERMUTE_MAX_PLACES = 4
"""하루 장소가 이보다 많으면 모든 순서 대신 한 장소 옮기기·이웃 맞바꾸기만 본다."""

# Spring `CourseValidator.stayOf`: 비었거나 30–300분 밖이면 90분
_SPRING_MIN_STAY = 30
_SPRING_MAX_STAY = 300
_SPRING_DEFAULT_STAY = 90

type _State = tuple[tuple[Item, ...], ...]
"""날마다 장소. `_State[d]`는 `d + 1`일차."""
type _Target = tuple[ViolationKind, int | None]


class RepairKind(StrEnum):
    """적용한 보정 종류."""

    FIX_DAYS = "fix_days"
    """`dayNumber`를 1–N 하루씩으로 맞춤."""
    REMOVE_INVALID = "remove_invalid"
    """후보에 없는 장소·중복 제거."""
    INSERT_REQUIRED = "insert_required"
    """꼭 포함 장소 삽입."""
    MOVE_CLOSED = "move_closed"
    """쉬는 요일·축제 기간 밖 장소를 다른 날로 이동."""
    REPLACE_CLOSED = "replace_closed"
    """쉬는 요일·축제 기간 밖 장소를 비슷한 후보로 교체."""
    REMOVE_CLOSED = "remove_closed"
    """쉬는 요일·축제 기간 밖 장소 제거 (이동·교체가 안 될 때)."""
    MOVE_EXCESS = "move_excess"
    """하루 장소 수 초과: 다른 날로 이동."""
    REMOVE_EXCESS = "remove_excess"
    """하루 장소 수 초과: 제거."""
    FILL_SHORTAGE = "fill_shortage"
    """하루 장소 수 부족: 장소 추가."""
    SHORTEN_STAY = "shorten_stay"
    """영업시간 밖: 체류 시간 단축."""
    REORDER = "reorder"
    """영업시간 밖: 같은 날 순서 교체."""
    REPLACE_HOURS = "replace_hours"
    """영업시간 밖: 비슷한 후보로 교체."""
    KIDS_SHORTEN = "kids_shorten"
    """아이 동반 20시 초과: 체류 시간 단축."""
    KIDS_REMOVE_LAST = "kids_remove_last"
    """아이 동반 20시 초과: 마지막 장소 제거."""


@dataclass(frozen=True, slots=True)
class RepairResult:
    course: Course
    """보정한 코스. 위반이 없던 코스는 받은 그대로다."""
    violations_before: list[Violation]
    """보정 전 위반 (Spring과 같은 순서·문장)."""
    violations_after: list[Violation]
    """보정 후에도 남은 위반. 비어 있으면 Spring 검증을 통과한다."""
    applied: list[RepairKind] = field(default_factory=list)
    """적용한 보정 종류 (처음 적용한 순서, 중복 없음)."""
    timed_out: bool = False
    """시간 상한에 걸려 보정을 도중에 멈췄는지."""


class RepairTexts(BaseModel):
    """`config/repair.json`: 보정이 새로 넣는 장소의 추천 이유와 체류 시간."""

    model_config = ConfigDict(alias_generator=to_camel, frozen=True, extra="ignore")

    reason: str = Field(min_length=1)
    """`{category}`는 후보의 소분류 이름."""
    reason_no_category: str = Field(min_length=1)
    stay_minutes: int = Field(ge=_SPRING_MIN_STAY, le=_SPRING_MAX_STAY)


@lru_cache
def load_texts(path: Path = TEXTS_PATH) -> RepairTexts:
    return RepairTexts.model_validate(json.loads(path.read_text(encoding="utf-8")))


def repair(
    request: AiCourseRequest,
    course: Course,
    course_index: int,
    *,
    budget_ms: float | None = None,
    min_stay_minutes: int | None = None,
    reason_max_chars: int | None = None,
    texts: RepairTexts | None = None,
) -> RepairResult:
    """코스 하나를 검사하고 고친다. `course_index`는 응답에서의 순서(0부터)다.

    위반 문장의 "코스 N: "은 `course_index + 1`이다. 설정값을 넘기지 않으면 `Settings`의
    `repair_budget_ms`·`repair_min_stay_min`·`reason_max_chars`를 쓴다.
    `budget_ms`를 넘기면 그때까지 가장 좋은 결과를 돌려준다 (`timed_out=True`).
    """
    started = time.perf_counter()
    number = course_index + 1
    checker = CourseChecker(request)
    before = checker.check(course, number).violations
    if not before:
        return RepairResult(course, [], [])
    if budget_ms is None or min_stay_minutes is None or reason_max_chars is None:
        settings = get_settings()
        if budget_ms is None:
            budget_ms = settings.repair_budget_ms
        if min_stay_minutes is None:
            min_stay_minutes = settings.repair_min_stay_min
        if reason_max_chars is None:
            reason_max_chars = settings.reason_max_chars
    try:
        repairer = _Repairer(
            request,
            checker,
            course,
            number,
            deadline=started + budget_ms / 1000,
            min_stay=max(min_stay_minutes, _SPRING_MIN_STAY),
            reason_max_chars=reason_max_chars,
            texts=load_texts() if texts is None else texts,
        )
        repairer.run()
        repaired = repairer.result_course()
    except Exception:
        # 보정은 덤이다. 실패해도 받은 코스를 돌려주고 Spring 검증·재요청에 맡긴다.
        logger.exception("repair_failed", extra={"course_number": number})
        return RepairResult(course, before, before)
    after = check_course(request, repaired, number)
    if len(after) > len(before) and not _has_shape_violation(before):
        return RepairResult(course, before, before, timed_out=repairer.timed_out)
    return RepairResult(repaired, before, after, list(repairer.applied), repairer.timed_out)


# ---------------------------------------------------------------------------
# 내부
# ---------------------------------------------------------------------------


def _has_shape_violation(violations: list[Violation]) -> bool:
    return any(
        v.kind in (ViolationKind.DAY_NUMBERS, ViolationKind.MISSING_DAYS) for v in violations
    )


def _target(violation: Violation) -> _Target:
    """위반을 가리키는 열쇠. 장소 위반은 (종류, 장소), 하루 장소 수는 (종류, 일차)."""
    if violation.content_id is not None:
        return violation.kind, violation.content_id
    return violation.kind, violation.day_number


def _effective_stay(item: Item) -> int:
    """Spring이 쓰는 체류 시간 (`CourseValidator.stayOf`)."""
    stay = item.stay_minutes
    if stay is None or not _SPRING_MIN_STAY <= stay <= _SPRING_MAX_STAY:
        return _SPRING_DEFAULT_STAY
    return stay


def _with_day(state: _State, d: int, items: Iterable[Item]) -> _State:
    return (*state[:d], tuple(items), *state[d + 1 :])


def _removed(state: _State, d: int, i: int) -> _State:
    return _with_day(state, d, state[d][:i] + state[d][i + 1 :])


def _inserted(state: _State, d: int, i: int, item: Item) -> _State:
    return _with_day(state, d, (*state[d][:i], item, *state[d][i:]))


def _replaced(state: _State, d: int, i: int, item: Item) -> _State:
    return _with_day(state, d, (*state[d][:i], item, *state[d][i + 1 :]))


def _ids(state: _State) -> set[int]:
    return {item.content_id for items in state for item in items}


def _distance2(a: tuple[float, float], b: tuple[float, float]) -> float:
    """순위를 매기는 데만 쓰는 거리 제곱 (등장방형 근사)."""
    d_lat = a[0] - b[0]
    d_lng = (a[1] - b[1]) * math.cos(math.radians(a[0]))
    return d_lat * d_lat + d_lng * d_lng


@dataclass(frozen=True, slots=True)
class _Eval:
    state: _State
    violations: list[Violation]
    gap: int
    """하루 장소 수가 범위에서 벗어난 정도의 합."""
    travel: int
    """이동 시간 합(분, Spring 이동 추정)."""

    @property
    def count(self) -> int:
        return len(self.violations)

    def targets(self) -> set[_Target]:
        return {_target(v) for v in self.violations}


class _Repairer:
    def __init__(
        self,
        request: AiCourseRequest,
        checker: CourseChecker,
        course: Course,
        number: int,
        *,
        deadline: float,
        min_stay: int,
        reason_max_chars: int,
        texts: RepairTexts,
    ) -> None:
        self.request = request
        self.checker = checker
        self.number = number
        self.deadline = deadline
        self.timed_out = False
        self.title = course.title
        self.summary = course.summary
        self.min_stay = min_stay
        self.reason_max_chars = reason_max_chars
        self.texts = texts

        self.candidates: dict[int, Candidate] = {}
        for candidate in request.candidates:
            self.candidates.setdefault(candidate.content_id, candidate)
        self.rank = {content_id: i for i, content_id in enumerate(self.candidates)}
        """후보 순서 = Spring 점수 높은 순. 작을수록 점수가 높다."""
        self.protected = {c.content_id for c in request.candidates if c.required}
        """꼭 포함 장소. 제거·교체하지 않는다."""

        conditions = request.conditions
        self.n_days = conditions.days()
        self.dates = [conditions.start_date + timedelta(days=d) for d in range(self.n_days)]
        self.min_per_day = request.rules.places_per_day.min
        self.max_per_day = request.rules.places_per_day.max
        self.origin = (
            None if conditions.origin is None else (conditions.origin.lat, conditions.origin.lng)
        )

        self.spare: list[Item] = []
        """코스에서 뺀 장소 (날짜 모양을 맞출 때·초과로 뺄 때). 부족한 날을 채울 때 먼저 쓴다."""
        self.applied: list[RepairKind] = []

        state = self._shape(course)
        self.current = self._evaluate(state)

    # --- 평가 -----------------------------------------------------------------

    def _evaluate(self, state: _State) -> _Eval:
        gap = sum(
            max(0, self.min_per_day - len(items)) + max(0, len(items) - self.max_per_day)
            for items in state
        )
        result = self.checker.check_days(state, self.number)
        return _Eval(state, result.violations, gap, result.move_minutes)

    def _out_of_time(self) -> bool:
        if not self.timed_out and time.perf_counter() >= self.deadline:
            self.timed_out = True
        return self.timed_out

    def _acceptable(self, new: _Eval, target: _Target | None) -> bool:
        cur = self.current
        if (new.count, new.gap) < (cur.count, cur.gap):
            return True
        return target is not None and new.count <= cur.count and target not in new.targets()

    def _best(
        self,
        options: Iterable[_State],
        target: _Target | None,
        tiebreak: Callable[[_State], tuple[int, ...]] | None = None,
    ) -> _Eval | None:
        """받아들일 수 있는 것 중 (위반 수, 장소 수 어긋남, 이동 시간, tiebreak)이 가장 작은 것."""
        best: _Eval | None = None
        best_key: tuple[int, ...] | None = None
        for state in options:
            if self._out_of_time():
                break
            new = self._evaluate(state)
            if not self._acceptable(new, target):
                continue
            key = (new.count, new.gap, new.travel, *(tiebreak(state) if tiebreak else ()))
            if best_key is None or key < best_key:
                best, best_key = new, key
        return best

    def _apply(self, new: _Eval, kind: RepairKind) -> None:
        self.current = new
        if kind not in self.applied:
            self.applied.append(kind)

    def _try(
        self,
        options: Iterable[_State],
        target: _Target | None,
        kind: RepairKind,
        tiebreak: Callable[[_State], tuple[int, ...]] | None = None,
    ) -> bool:
        best = self._best(options, target, tiebreak)
        if best is None:
            return False
        self._apply(best, kind)
        return True

    # --- 흐름 -----------------------------------------------------------------

    def run(self) -> None:
        stages = (
            self._remove_invalid,
            self._insert_required,
            self._fix_closed_days,
            self._fix_counts,
            self._fix_hours,
            self._fix_kids,
        )
        for _ in range(_MAX_ROUNDS):
            start = self.current.state
            for stage in stages:
                if not self.current.violations or self._out_of_time():
                    return
                self._guarded(stage)
            if self.current.state == start:
                return

    def _guarded(self, stage: Callable[[], None]) -> None:
        """단계 뒤 위반 수가 늘었으면 그 단계를 되돌린다."""
        before = self.current
        applied = len(self.applied)
        spare = list(self.spare)
        stage()
        if self.current.count > before.count:
            self.current = before
            del self.applied[applied:]
            self.spare = spare

    def result_course(self) -> Course:
        return Course(
            title=self.title,
            summary=self.summary,
            days=[
                Day(day_number=d + 1, items=list(items))
                for d, items in enumerate(self.current.state)
            ],
        )

    # --- 0. 날짜 모양 -----------------------------------------------------------

    def _shape(self, course: Course) -> _State:
        """`dayNumber` 1–N을 하루씩. 범위 밖이거나 두 번째로 나온 날의 장소는 `spare`로."""
        by_number: dict[int, tuple[Item, ...]] = {}
        for day in course.days:
            if 1 <= day.day_number <= self.n_days and day.day_number not in by_number:
                by_number[day.day_number] = tuple(day.items)
            else:
                self.spare.extend(day.items)
        if self.spare or len(by_number) != self.n_days:
            self.applied.append(RepairKind.FIX_DAYS)
        return tuple(by_number.get(n, ()) for n in range(1, self.n_days + 1))

    # --- 1. 후보 밖·중복 --------------------------------------------------------

    def _remove_invalid(self) -> None:
        not_candidate = set()
        duplicate = set()
        for v in self.current.violations:
            if v.kind is ViolationKind.NOT_CANDIDATE:
                not_candidate.add((v.day_number, v.content_id))
            elif v.kind is ViolationKind.DUPLICATE:
                duplicate.add((v.day_number, v.content_id))
        if not not_candidate and not duplicate:
            return
        seen: set[int] = set()
        days: list[tuple[Item, ...]] = []
        for d, items in enumerate(self.current.state):
            keep: list[Item] = []
            for item in items:
                key = (d + 1, item.content_id)
                if key in not_candidate:
                    continue
                if key in duplicate and item.content_id in seen:
                    continue
                if item.content_id in self.candidates:
                    seen.add(item.content_id)
                keep.append(item)
            days.append(tuple(keep))
        new = self._evaluate(tuple(days))
        if new.count <= self.current.count:
            self._apply(new, RepairKind.REMOVE_INVALID)

    # --- 2. 꼭 포함 누락 ---------------------------------------------------------

    def _insert_required(self) -> None:
        for v in list(self.current.violations):
            if v.kind is not ViolationKind.REQUIRED_MISSING or v.content_id is None:
                continue
            state = self.current.state
            if v.content_id in _ids(state):
                continue
            item = self._item_for(v.content_id)
            options = (
                _inserted(state, d, i, item)
                for d in range(self.n_days)
                for i in range(len(state[d]) + 1)
            )
            self._try(options, _target(v), RepairKind.INSERT_REQUIRED)

    # --- 3. 쉬는 요일·축제 기간 밖 ------------------------------------------------

    def _fix_closed_days(self) -> None:
        kinds = (ViolationKind.REST_DAY, ViolationKind.FESTIVAL_DATE)
        for v in [v for v in self.current.violations if v.kind in kinds]:
            target = _target(v)
            if target not in self.current.targets() or v.content_id is None:
                continue
            location = self._locate(v.content_id)
            if location is None:
                continue
            d, i = location
            state = self.current.state
            item = state[d][i]
            without = _removed(state, d, i)
            moves = (
                _inserted(without, d2, j, item)
                for d2 in range(self.n_days)
                if d2 != d
                for j in range(len(without[d2]) + 1)
            )
            if self._try(moves, target, RepairKind.MOVE_CLOSED):
                continue
            if self._try(self._replacements(state, d, i), target, RepairKind.REPLACE_CLOSED):
                continue
            self._try([without], target, RepairKind.REMOVE_CLOSED)

    # --- 4. 하루 장소 수 ---------------------------------------------------------

    def _fix_counts(self) -> None:
        for d in range(self.n_days):
            self._fix_excess(d)
        for d in range(self.n_days):
            self._fix_shortage(d)

    def _fix_excess(self, d: int) -> None:
        target: _Target = (ViolationKind.PLACES_PER_DAY, d + 1)
        while len(self.current.state[d]) > self.max_per_day:
            state = self.current.state
            # 꼭 포함이 아닌 장소 중 점수가 낮은 것부터
            movable = sorted(
                (i for i, item in enumerate(state[d]) if item.content_id not in self.protected),
                key=lambda i: -self.rank.get(state[d][i].content_id, len(self.rank)),
            )
            for i in movable:
                item = state[d][i]
                without = _removed(state, d, i)
                moves = (
                    _inserted(without, d2, j, item)
                    for d2 in range(self.n_days)
                    if d2 != d and len(without[d2]) < self.max_per_day
                    for j in range(len(without[d2]) + 1)
                )
                if self._try(moves, target, RepairKind.MOVE_EXCESS):
                    break
                if self._try([without], target, RepairKind.REMOVE_EXCESS):
                    if item.content_id in self.candidates:
                        self.spare.append(item)
                    break
            else:
                return

    def _fix_shortage(self, d: int) -> None:
        target: _Target = (ViolationKind.PLACES_PER_DAY, d + 1)
        while len(self.current.state[d]) < self.min_per_day:
            if not self._try(self._fills(self.current.state, d), target, RepairKind.FILL_SHORTAGE):
                return

    def _fills(self, state: _State, d: int) -> Iterator[_State]:
        """`d`일차에 넣어 볼 장소: 뺀 장소·안 쓴 후보 중 그날 장소와 가까운 것, 다른 날의 여유분."""
        used = _ids(state)
        day = self.dates[d]
        pool: dict[int, Item] = {}
        for item in self.spare:
            candidate = self.candidates.get(item.content_id)
            if candidate is not None and item.content_id not in used and is_open_on(candidate, day):
                pool.setdefault(item.content_id, item)
        anchors = self._anchors(state, d)
        others = [
            c
            for c in self.candidates.values()
            if c.content_id not in used
            and c.content_id not in pool
            and c.content_id not in self.protected
            and is_open_on(c, day)
        ]
        others.sort(key=lambda c: (self._closeness(c, anchors), self.rank[c.content_id]))
        for c in others[: max(0, _FILL_LIMIT - len(pool))]:
            pool[c.content_id] = self._new_item(c.content_id)
        for item in pool.values():
            for i in range(len(state[d]) + 1):
                yield _inserted(state, d, i, item)
        # 다른 날의 여유분(최소보다 많은 날의 꼭 포함이 아닌 장소)을 옮겨 온다.
        for d2 in range(self.n_days):
            if d2 == d or len(state[d2]) <= self.min_per_day:
                continue
            for i2, item in enumerate(state[d2]):
                if item.content_id in self.protected:
                    continue
                without = _removed(state, d2, i2)
                for i in range(len(without[d]) + 1):
                    yield _inserted(without, d, i, item)

    def _anchors(self, state: _State, d: int) -> list[tuple[float, float]]:
        """`d`일차와 가까운지 잴 기준점: 그날 장소, 없으면 앞날 마지막·출발지·뒷날 첫 장소."""
        points = [self._point(item) for item in state[d]]
        if not points:
            previous = next((state[p][-1] for p in range(d - 1, -1, -1) if state[p]), None)
            following = next((state[n][0] for n in range(d + 1, self.n_days) if state[n]), None)
            if previous is not None:
                points.append(self._point(previous))
            elif self.origin is not None:
                points.append(self.origin)
            if following is not None:
                points.append(self._point(following))
        return [p for p in points if p is not None]

    def _point(self, item: Item) -> tuple[float, float] | None:
        candidate = self.candidates.get(item.content_id)
        return None if candidate is None else (candidate.lat, candidate.lng)

    @staticmethod
    def _closeness(candidate: Candidate, anchors: list[tuple[float, float]]) -> float:
        if not anchors:
            return 0.0
        point = (candidate.lat, candidate.lng)
        return min(_distance2(anchor, point) for anchor in anchors)

    # --- 5. 영업시간 밖 ----------------------------------------------------------

    def _fix_hours(self) -> None:
        for v in [v for v in self.current.violations if v.kind is ViolationKind.HOURS]:
            target = _target(v)
            if target not in self.current.targets() or v.content_id is None:
                continue
            location = self._locate(v.content_id)
            if location is None:
                continue
            d, i = location
            state = self.current.state
            if self._try(
                self._shortenings(state, d, i),
                target,
                RepairKind.SHORTEN_STAY,
                self._less_shortening(d),
            ):
                continue
            if self._try(self._reorders(state, d, i), target, RepairKind.REORDER):
                continue
            self._try(self._replacements(state, d, i), target, RepairKind.REPLACE_HOURS)

    def _shortenings(self, state: _State, d: int, last: int) -> Iterator[_State]:
        """`d`일차 0..`last`번째 장소의 체류 시간을 줄인 경우들 (하나씩, 함께).

        하한(`min_stay`)보다 이미 짧은 체류는 그대로 둔다 (늘리지 않는다).
        """
        items = state[d]
        stays = [_effective_stay(item) for item in items]
        for j in range(last + 1):
            for stay in self._shorter(stays[j]):
                yield _replaced(state, d, j, items[j].model_copy(update={"stay_minutes": stay}))
        if last == 0:
            return
        previous = stays
        for delta in _SHORTEN_DELTAS:
            new_stays = [
                min(stay, max(self.min_stay, stay - delta)) if j <= last else stay
                for j, stay in enumerate(stays)
            ]
            if new_stays == previous:
                continue
            previous = new_stays
            yield _with_day(
                state,
                d,
                (
                    item if new == old else item.model_copy(update={"stay_minutes": new})
                    for item, old, new in zip(items, stays, new_stays, strict=True)
                ),
            )

    def _shorter(self, stay: int) -> list[int]:
        """`stay`보다 짧고 하한 이상인 체류 시간들 (긴 것부터)."""
        values = {max(self.min_stay, stay - delta) for delta in _SHORTEN_DELTAS}
        return sorted((v for v in values if v < stay), reverse=True)

    def _less_shortening(self, d: int) -> Callable[[_State], tuple[int, ...]]:
        """체류 시간을 덜 줄인 쪽을 고른다."""

        def key(state: _State) -> tuple[int, ...]:
            return (-sum(_effective_stay(item) for item in state[d]),)

        return key

    def _reorders(self, state: _State, d: int, i: int) -> Iterator[_State]:
        items = state[d]
        if len(items) <= _PERMUTE_MAX_PLACES:
            for order in itertools.permutations(range(len(items))):
                if list(order) != sorted(order):
                    yield _with_day(state, d, (items[k] for k in order))
            return
        # 장소가 많으면: 위반한 장소를 다른 자리로 옮기기, 이웃한 두 장소 맞바꾸기
        without = items[:i] + items[i + 1 :]
        for j in range(len(items)):
            if j != i:
                yield _with_day(state, d, (*without[:j], items[i], *without[j:]))
        for j in range(len(items) - 1):
            if i not in (j, j + 1):
                swapped = list(items)
                swapped[j], swapped[j + 1] = swapped[j + 1], swapped[j]
                yield _with_day(state, d, swapped)

    # --- 3·5. 비슷한 후보로 교체 ---------------------------------------------------

    def _replacements(self, state: _State, d: int, i: int) -> Iterator[_State]:
        """같은 소분류 먼저, 그다음 가까운 순으로 안 쓴 후보를 같은 자리에 넣는다."""
        old_item = state[d][i]
        if old_item.content_id in self.protected:
            return
        old = self.candidates.get(old_item.content_id)
        if old is None:
            return
        used = _ids(state)
        day = self.dates[d]
        pool = [
            c
            for c in self.candidates.values()
            if c.content_id not in used
            and c.content_id not in self.protected
            and is_open_on(c, day)
        ]
        point = (old.lat, old.lng)
        pool.sort(
            key=lambda c: (
                c.category != old.category,
                _distance2(point, (c.lat, c.lng)),
                self.rank[c.content_id],
            )
        )
        for c in pool[:_SIMILAR_LIMIT]:
            yield _replaced(state, d, i, self._new_item(c.content_id, old_item.stay_minutes))

    # --- 6. 아이 동반 20시 초과 ----------------------------------------------------

    def _fix_kids(self) -> None:
        for d in range(self.n_days):
            for _ in range(len(self.current.state[d]) + 1):
                late = [
                    v
                    for v in self.current.violations
                    if v.kind is ViolationKind.KIDS_LATE and v.day_number == d + 1
                ]
                if not late:
                    break
                state = self.current.state
                last = len(state[d]) - 1
                target = _target(late[-1])
                if self._try(
                    self._shortenings(state, d, last),
                    target,
                    RepairKind.KIDS_SHORTEN,
                    self._less_shortening(d),
                ):
                    continue
                removable = [
                    i for i, item in enumerate(state[d]) if item.content_id not in self.protected
                ]
                if not removable or not self._try(
                    [_removed(state, d, removable[-1])], target, RepairKind.KIDS_REMOVE_LAST
                ):
                    break

    # --- 도움 함수 ---------------------------------------------------------------

    def _locate(self, content_id: int) -> tuple[int, int] | None:
        for d, items in enumerate(self.current.state):
            for i, item in enumerate(items):
                if item.content_id == content_id:
                    return d, i
        return None

    def _item_for(self, content_id: int) -> Item:
        """코스에서 뺀 같은 장소가 있으면 그것(추천 이유를 살린다), 없으면 새 장소."""
        for item in self.spare:
            if item.content_id == content_id:
                return item
        return self._new_item(content_id)

    def _new_item(self, content_id: int, stay_minutes: int | None = None) -> Item:
        candidate = self.candidates[content_id]
        if candidate.category:
            reason = self.texts.reason.format(category=candidate.category)
        else:
            reason = self.texts.reason_no_category
        return Item(
            content_id=content_id,
            stay_minutes=self.texts.stay_minutes if stay_minutes is None else stay_minutes,
            reason=reason[: self.reason_max_chars],
        )
