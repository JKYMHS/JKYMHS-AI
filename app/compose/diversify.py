"""코스 사이 겹침 줄이기 (`diversify`, PRD 3.4, TRD 5.5).

겹침은 두 코스에서 꼭 포함 장소를 뺀 장소 집합의 "작은 쪽 기준 겹친 비율"이다.

    겹침(A, B) = |A ∩ B| ÷ min(|A|, |B|)    (min이 0이면 0)

Jaccard(|A ∩ B| ÷ |A ∪ B|)를 쓰지 않는 이유: 한 코스가 다른 코스에 거의 포함될 때도
Jaccard는 낮게 나온다. 사용자에게는 "작은 코스의 대부분이 다른 코스에 또 나온다"가 문제다.

겹침이 `COURSE_OVERLAP_MAX`(기본 0.5)를 넘는 코스 쌍(앞 i, 뒤 j)마다, 뒤 코스 j의 겹친 장소를
하나씩 다른 후보로 바꾼다. 앞 코스부터 차례로(2–1, 3–1, 3–2) 처리한다.

교체 후보는 아래를 모두 만족하는 것이다.
- 꼭 포함 장소가 아니고, 코스 j와 코스 i에 없다.
- 그날 연다(쉬는 요일·축제 기간, `nearest.is_open_on`).
- 바꾼 뒤 코스 j와 다른 앞 코스(i 말고)의 겹침이 한도를 넘어 늘지 않는다.

그중 다른 코스에서 덜 쓰인 것을 먼저, 같으면 코스 j의 성격(`config/course_themes.json`) 점수가
높은 것을 먼저 고른다. 점수 = rankWeight × 순위 점수 + proximityWeight × 가까움 점수.
순위 점수는 Spring 후보 순서(점수 높은 순)로 1(맨 앞)–0(맨 뒤), 가까움 점수는 그 자리에 넣을 때
같은 날 앞뒤 장소 사이에서 늘어나는 거리(우회 거리)로 계산한다.

바꾼 뒤 `app.rules.validate`로 코스 j **하나만** 검사해(그 코스만 담은 응답, 코스 수 규칙 제외)
위반이 늘면 그 교체는 되돌리고 다음 후보를 본다. 응답 전체를 검사하면 코스 수가 `rules.courses`와
다를 때 `validate`가 코스 수 위반 하나만 내고 끝나 비교가 되지 않기 때문이다.
일차 구성(`dayNumber` 1–N 하루씩)이 틀린 코스는 `validate`가 그 뒤 규칙을 검사하지 않아 교체가
위반을 늘리는지 알 수 없으므로 바꾸지 않는다.
꼭 포함 장소는 바꾸지 않는다. 바꿀 후보가 없으면 그대로 둔다.
바꾼 장소의 머무는 시간은 원래 장소의 값을 쓰고, 추천 이유는 기본 문장(`reason_rules.json`)이다.
"""

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from app.compose.nearest import is_open_on
from app.compose.reasons import ReasonRules, load_reason_rules
from app.compose.themes import CourseTheme, CourseThemes, load_themes
from app.config import Settings, get_settings
from app.contract import AiCourseRequest, AiCourseResponse, Candidate, Course, Item
from app.rules import validate

_MAX_TRIES_PER_PLACE = 5
"""겹친 장소 하나에 시도할 교체 후보 수. 위반이 늘어 되돌리면 다음 후보를 본다."""

_EARTH_RADIUS_KM = 6371.0


@dataclass(frozen=True)
class PairOverlap:
    first: int
    """앞 코스 번호(1부터)."""
    second: int
    """뒤 코스 번호(1부터)."""
    before: float
    after: float


@dataclass(frozen=True)
class Swap:
    course_number: int
    """바꾼 코스 번호(1부터)."""
    day_number: int
    removed: int
    """빠진 `contentId`."""
    added: int
    """들어간 `contentId`."""
    against: int
    """겹침을 줄이려던 앞 코스 번호."""


@dataclass(frozen=True)
class DiversifyResult:
    courses: list[Course]
    overlaps: list[PairOverlap] = field(default_factory=list)
    """코스 쌍별 겹침 (전·후)."""
    swaps: list[Swap] = field(default_factory=list)
    """받아들인 교체."""
    reverted: list[Swap] = field(default_factory=list)
    """위반이 늘어 되돌린 교체."""

    @property
    def max_before(self) -> float:
        return max((p.before for p in self.overlaps), default=0.0)

    @property
    def max_after(self) -> float:
        return max((p.after for p in self.overlaps), default=0.0)


def place_ids(course: Course, exclude: set[int] | frozenset[int] = frozenset()) -> set[int]:
    """코스의 장소 `contentId` 집합 (`exclude` 제외)."""
    return {item.content_id for day in course.days for item in day.items} - exclude


def overlap(a: Course, b: Course, required: set[int] | frozenset[int] = frozenset()) -> float:
    """꼭 포함 장소(`required`)를 뺀 두 코스의 작은 쪽 기준 겹친 비율 (0–1)."""
    first, second = place_ids(a, required), place_ids(b, required)
    smaller = min(len(first), len(second))
    if smaller == 0:
        return 0.0
    return len(first & second) / smaller


def pair_overlaps(courses: Sequence[Course], required: set[int]) -> list[tuple[int, int, float]]:
    """(앞 번호, 뒤 번호, 겹침) 목록. 번호는 1부터."""
    return [
        (i + 1, j + 1, overlap(courses[i], courses[j], required))
        for j in range(len(courses))
        for i in range(j)
    ]


def diversify(
    request: AiCourseRequest,
    courses: Sequence[Course],
    *,
    settings: Settings | None = None,
    themes: CourseThemes | None = None,
    reason_rules: ReasonRules | None = None,
) -> DiversifyResult:
    """코스 사이 겹침이 한도를 넘으면 뒤 코스의 겹친 장소를 바꾼 새 코스 목록을 돌려준다.

    한도는 `settings`(없으면 `get_settings()`)의 `COURSE_OVERLAP_MAX`, 새 장소의 추천 이유 길이
    한도는 `REASON_MAX_CHARS`다. 입력 코스는 바꾸지 않는다.
    """
    settings = settings or get_settings()
    return _Diversifier(
        request,
        courses,
        overlap_max=settings.course_overlap_max,
        reason_max_chars=settings.reason_max_chars,
        themes=themes or load_themes(),
        reason_rules=reason_rules or load_reason_rules(),
    ).run()


class _Diversifier:
    def __init__(
        self,
        request: AiCourseRequest,
        courses: Sequence[Course],
        *,
        overlap_max: float,
        reason_max_chars: int,
        themes: CourseThemes,
        reason_rules: ReasonRules,
    ) -> None:
        self.request = request
        self.courses = [c.model_copy(deep=True) for c in courses]
        self.overlap_max = overlap_max
        self.reason_max_chars = reason_max_chars
        self.themes = themes
        self.reason_rules = reason_rules

        by_id: dict[int, Candidate] = {}
        for c in request.candidates:
            first = by_id.get(c.content_id)
            if first is None:
                by_id[c.content_id] = c
            elif c.required and not first.required:
                by_id[c.content_id] = first.model_copy(update={"required": True})
        self.by_id = by_id
        self.required = {cid for cid, c in by_id.items() if c.required}
        last = max(len(by_id) - 1, 1)
        self.rank = {cid: 1 - index / last for index, cid in enumerate(by_id)}

        # 코스 하나만 검사하기 위한 요청 (코스 수 규칙 1을 빼려고 `rules.courses`만 1로 바꾼다)
        self._single = request.model_copy(
            update={"rules": request.rules.model_copy(update={"courses": 1})}
        )

        self.swaps: list[Swap] = []
        self.reverted: list[Swap] = []

    def run(self) -> DiversifyResult:
        before = pair_overlaps(self.courses, self.required)
        for j in range(1, len(self.courses)):
            for i in range(j):
                self._reduce(i, j)
        after = pair_overlaps(self.courses, self.required)
        overlaps = [
            PairOverlap(first, second, b, a)
            for (first, second, b), (_, _, a) in zip(before, after, strict=True)
        ]
        return DiversifyResult(self.courses, overlaps, self.swaps, self.reverted)

    def _overlap(self, i: int, course: Course) -> float:
        return overlap(self.courses[i], course, self.required)

    def _reduce(self, i: int, j: int) -> None:
        """코스 i와의 겹침이 한도 안에 들 때까지 코스 j의 겹친 장소를 하나씩 바꾼다."""
        while self._overlap(i, self.courses[j]) > self.overlap_max:
            shared = place_ids(self.courses[i], self.required)
            slots = [
                (d, k)
                for d, day in enumerate(self.courses[j].days)
                for k, item in enumerate(day.items)
                if item.content_id in shared
            ]
            # 뒤쪽 장소부터 바꾼다: 첫날 앞쪽(출발지 근처)의 동선을 덜 흔든다.
            if not any(self._replace(i, j, d, k) for d, k in reversed(slots)):
                return

    def _replace(self, i: int, j: int, d: int, k: int) -> bool:
        """코스 j의 d번째 날 k번째 장소를 바꾼다. 바꿨으면 `True`."""
        course = self.courses[j]
        if not self._days_ok(course):
            return False
        day = course.days[d]
        old = day.items[k]
        day_date = self.request.conditions.start_date + timedelta(days=day.day_number - 1)
        in_pair = place_ids(course) | place_ids(self.courses[i])
        usage = Counter(
            cid for n, other in enumerate(self.courses) if n != j for cid in place_ids(other)
        )
        theme = self.themes.for_course(j)
        neighbors = (
            self._point(day.items[k - 1].content_id) if k > 0 else None,
            self._point(day.items[k + 1].content_id) if k + 1 < len(day.items) else None,
            self._point(old.content_id),
        )
        pool = [
            c
            for c in self.by_id.values()
            if not c.required and c.content_id not in in_pair and is_open_on(c, day_date)
        ]
        pool.sort(key=lambda c: (usage[c.content_id], -self._score(c, theme, neighbors)))

        others = [n for n in range(j) if n != i]
        overlap_before = {n: self._overlap(n, course) for n in others}
        baseline = self._violations(course)
        tries = 0
        for candidate in pool:
            trial = self._with_item(course, d, k, candidate)
            if any(
                self._overlap(n, trial) > max(overlap_before[n], self.overlap_max) for n in others
            ):
                continue
            swap = Swap(j + 1, day.day_number, old.content_id, candidate.content_id, i + 1)
            if self._violations(trial) > baseline:
                self.reverted.append(swap)
                tries += 1
                if tries >= _MAX_TRIES_PER_PLACE:
                    return False
                continue
            self.courses[j] = trial
            self.swaps.append(swap)
            return True
        return False

    def _with_item(self, course: Course, d: int, k: int, candidate: Candidate) -> Course:
        trial = course.model_copy(deep=True)
        old = trial.days[d].items[k]
        reason = self.reason_rules.default_reason_for(
            candidate, self.request.conditions.companion, self.reason_max_chars
        )
        trial.days[d].items[k] = Item(
            content_id=candidate.content_id, stay_minutes=old.stay_minutes, reason=reason
        )
        return trial

    def _days_ok(self, course: Course) -> bool:
        """`dayNumber`가 1–N 하루씩 있는지 (Spring 규칙 2)."""
        days = self.request.conditions.days()
        return sorted(day.day_number for day in course.days) == list(range(1, days + 1))

    def _violations(self, course: Course) -> int:
        """`course` 하나의 Spring 검증 위반 수 (코스 수 규칙 제외)."""
        return len(validate(self._single, AiCourseResponse(courses=[course])))

    def _point(self, content_id: int) -> tuple[float, float] | None:
        c = self.by_id.get(content_id)
        return None if c is None else (c.lat, c.lng)

    def _score(
        self,
        candidate: Candidate,
        theme: CourseTheme,
        neighbors: tuple[
            tuple[float, float] | None, tuple[float, float] | None, tuple[float, float] | None
        ],
    ) -> float:
        prev, nxt, old = neighbors
        here = (candidate.lat, candidate.lng)
        if prev is not None and nxt is not None:
            detour = _km(prev, here) + _km(here, nxt) - _km(prev, nxt)
        elif prev is not None or nxt is not None:
            detour = _km(prev or nxt or here, here)
        elif old is not None:
            detour = _km(old, here)
        else:
            detour = 0.0
        proximity = 1 / (1 + max(detour, 0.0) / self.themes.proximity_scale_km)
        return theme.rank_weight * self.rank[candidate.content_id] + (
            theme.proximity_weight * proximity
        )


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """두 좌표 사이 거리(km, 하버사인)."""
    lat1, lng1 = map(math.radians, a)
    lat2, lng2 = map(math.radians, b)
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    )
    return 2 * _EARTH_RADIUS_KM * math.asin(math.sqrt(h))
