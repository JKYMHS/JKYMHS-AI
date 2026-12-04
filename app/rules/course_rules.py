"""Spring `CourseValidator` 규칙 1–10 (TRD 3.4).

기준은 Spring 코드다 (`JKYMHS-Backend` `develop`):

- `recommendation/service/CourseValidator.java`: 검사 순서와 위반 문장
- `recommendation/service/CourseTimeline.java`, `recommendation/entity/MealType.java`:
  시각 계산과 식사 칸
- `route/service/RouteService.java`의 `estimate`·`distanceMeters`: 직선거리 어림 이동 시간
- `recommendation/service/RecommendationWorker.java`: `CourseContext`를 만드는 방법
- `user/entity/TimeOfDay.java`: 둘째 날부터의 시작 시각

Spring은 재요청 때 `validate`가 돌려준 문장을 그대로 `violations`에 담아 보낸다.
그래서 순서와 문장이 Spring과 글자 하나까지 같아야 한다.
규칙을 바꾸려면 Spring 코드가 먼저 바뀌어야 한다.

`CourseContext`는 요청(`AiCourseRequest`)에서 만든다. Spring은 같은 값으로 요청을 만들기 때문에,
아래 두 가지를 빼면 같은 값이 나온다.

- 꼭 포함 장소의 순서: Spring은 사용자가 고른 순서(`sortOrder`), 여기서는 후보 순서(점수 순)다.
  꼭 포함 장소가 둘 이상 빠졌을 때 위반 문장의 순서만 다를 수 있다.
- 출발지가 없을 때: Spring은 출발지가 늘 있다. 여기서는 첫날 첫 장소의 이동을 0분으로 본다
  (Spring `checkHours`가 `from == null`일 때 하는 것과 같다).

출발지 좌표는 거리 계산에만 쓴다. 로그에 남기지 않는다 (TRD 8).
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, time, timedelta
from enum import Enum, StrEnum
from functools import lru_cache

from app.contract import AiCourseRequest, AiCourseResponse, Candidate, Course, Item, Point

__all__ = [
    "CourseCheck",
    "CourseChecker",
    "DayTimeline",
    "MealSlot",
    "MealType",
    "PlaceSlot",
    "Violation",
    "ViolationKind",
    "check_course",
    "course_timeline",
    "day_starts",
    "validate",
]

# CourseValidator
_MIN_STAY_MINUTES = 30
_MAX_STAY_MINUTES = 300
_DEFAULT_STAY_MINUTES = 90
_KIDS_LAST_END_MINUTES = 20 * 60

# TimeOfDay.startTime
_TIME_OF_DAY_START = {
    "early": time(9, 0),
    "morning": time(10, 0),
    "afternoon": time(13, 0),
}

# RecommendationWorker.toAiCandidate가 DayOfWeek.name()을 세 글자로 줄인다.
# 위반 문장에는 전체 이름을 쓴다.
_DAY_OF_WEEK = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")

# RouteService
_ESTIMATE_WALK_METERS_PER_MINUTE = 4000.0 / 60
_ESTIMATE_CAR_METERS_PER_MINUTE = 30000.0 / 60
_ESTIMATE_WALK_LIMIT_METERS = 1000
_EARTH_RADIUS_METERS = 6_371_000

# CourseTimeline
_EARLY_MEAL_MARGIN_MINUTES = 60
_MEAL_MINUTES = 60
_LAST_MINUTE_OF_DAY = 23 * 60 + 59


# ---------------------------------------------------------------------------
# 시각 계산 (CourseTimeline, MealType)
# ---------------------------------------------------------------------------


class MealType(Enum):
    """식사 칸. 시작 시각이 [창 시작, 창 끝 − 60분] 안일 때만 넣고, 길이는 60분이다."""

    LUNCH = (time(11, 30), time(13, 30))
    DINNER = (time(17, 30), time(19, 30))

    @property
    def window_start(self) -> int:
        return _to_minutes(self.value[0])

    @property
    def latest_start(self) -> int:
        return _to_minutes(self.value[1]) - _MEAL_MINUTES


@dataclass(frozen=True, slots=True)
class PlaceSlot:
    """장소 칸. 시각은 0시부터의 분이다 (자정을 넘기면 1440 이상)."""

    index: int
    """그날 장소 목록에서의 순서 (0부터)."""
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class MealSlot:
    """식사 칸. 시각은 0시부터의 분이다."""

    meal_type: MealType
    start: int
    end: int


type Slot = PlaceSlot | MealSlot


def _to_minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _to_time(minutes: int) -> time:
    """화면에 낼 시각. 0:00 아래와 23:59 위는 끝에서 멈춘다 (`CourseTimeline.toTime`)."""
    clamped = min(max(minutes, 0), _LAST_MINUTE_OF_DAY)
    return time(clamped // 60, clamped % 60)


def _hhmm(value: time) -> str:
    """Java `LocalTime.toString()` (초가 0이면 `HH:mm`)."""
    return value.strftime("%H:%M")


def _in_window(cursor: int, meal_type: MealType) -> bool:
    return meal_type.window_start <= cursor <= meal_type.latest_start


def _meals(cursor: int, next_minutes: int, slots: list[Slot], done: set[MealType]) -> int:
    for meal_type in MealType:
        if meal_type in done:
            continue
        window_start = meal_type.window_start
        if _in_window(cursor, meal_type):
            slots.append(MealSlot(meal_type, cursor, cursor + _MEAL_MINUTES))
            cursor += _MEAL_MINUTES
            done.add(meal_type)
        elif (
            window_start - _EARLY_MEAL_MARGIN_MINUTES <= cursor < window_start
            and cursor + next_minutes > meal_type.latest_start
        ):
            slots.append(MealSlot(meal_type, window_start, window_start + _MEAL_MINUTES))
            cursor = window_start + _MEAL_MINUTES
            done.add(meal_type)
    return cursor


def _layout(
    day_start: time, stay_minutes: Sequence[int], move_minutes: Sequence[int]
) -> list[Slot]:
    """하루 일정의 칸 (`CourseTimeline.layout`).

    `move_minutes[i]`는 i번째 장소로 "들어오는" 이동 시간이다 (출발점 → 첫 장소 포함).
    """
    slots: list[Slot] = []
    done: set[MealType] = set()
    cursor = _to_minutes(day_start)
    for i, (stay, move) in enumerate(zip(stay_minutes, move_minutes, strict=True)):
        if i > 0:
            cursor = _meals(cursor, move + stay, slots, done)
        cursor += move
        slots.append(PlaceSlot(i, cursor, cursor + stay))
        cursor += stay
    if stay_minutes:
        for meal_type in MealType:
            if meal_type not in done and _in_window(cursor, meal_type):
                slots.append(MealSlot(meal_type, cursor, cursor + _MEAL_MINUTES))
                cursor += _MEAL_MINUTES
                done.add(meal_type)
    return slots


# ---------------------------------------------------------------------------
# 이동 시간 어림 (RouteService.estimate)
# ---------------------------------------------------------------------------


def _java_round(value: float) -> int:
    """Java `Math.round(double)`: 가장 가까운 정수, 0.5는 +∞ 쪽으로."""
    floor = math.floor(value)
    return floor + 1 if value - floor >= 0.5 else floor


def _distance_meters(from_lat: float, from_lng: float, to_lat: float, to_lng: float) -> int:
    """하버사인 직선거리(m) (`RouteService.distanceMeters`)."""
    d_lat = math.radians(to_lat - from_lat)
    d_lng = math.radians(to_lng - from_lng)
    a = math.sin(d_lat / 2) * math.sin(d_lat / 2) + math.cos(math.radians(from_lat)) * math.cos(
        math.radians(to_lat)
    ) * math.sin(d_lng / 2) * math.sin(d_lng / 2)
    return _java_round(2 * _EARTH_RADIUS_METERS * math.atan2(math.sqrt(a), math.sqrt(1 - a)))


@lru_cache(maxsize=65536)
def _estimate_minutes(from_lat: float, from_lng: float, to_lat: float, to_lng: float) -> int:
    """직선거리 어림 이동 시간(분) (`RouteService.estimate`).

    1km 이하는 도보 4km/h, 그 이상은 자동차 30km/h로 본다.
    """
    distance = _distance_meters(from_lat, from_lng, to_lat, to_lng)
    if distance <= _ESTIMATE_WALK_LIMIT_METERS:
        speed = _ESTIMATE_WALK_METERS_PER_MINUTE
    else:
        speed = _ESTIMATE_CAR_METERS_PER_MINUTE
    return max(1, math.ceil(distance / speed))


# ---------------------------------------------------------------------------
# 요청 → CourseContext (RecommendationWorker)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Context:
    candidates: dict[int, Candidate]
    required_ids: list[int]
    start_date: date
    days: int
    min_per_day: int
    max_per_day: int
    kids: bool
    first_day_start: time
    later_day_start: time
    origin: Point | None
    courses: int

    def day_start(self, day_number: int) -> time:
        return self.first_day_start if day_number == 1 else self.later_day_start


def _context(request: AiCourseRequest) -> _Context:
    candidates: dict[int, Candidate] = {}
    for candidate in request.candidates:
        # Collectors.toMap(..., (a, b) -> a, LinkedHashMap::new): 같은 id는 먼저 온 것
        candidates.setdefault(candidate.content_id, candidate)
    conditions = request.conditions
    return _Context(
        candidates=candidates,
        required_ids=[c.content_id for c in candidates.values() if c.required],
        start_date=conditions.start_date,
        days=conditions.days(),
        min_per_day=request.rules.places_per_day.min,
        max_per_day=request.rules.places_per_day.max,
        kids=conditions.companion == "kids",
        first_day_start=conditions.start_time,
        later_day_start=_TIME_OF_DAY_START[conditions.time_of_day],
        origin=conditions.origin,
        courses=request.rules.courses,
    )


def _stay_of(stay_minutes: int | None) -> int:
    """비었거나 30–300분 밖이면 90분 (`CourseValidator.stayOf`)."""
    if stay_minutes is None or not _MIN_STAY_MINUTES <= stay_minutes <= _MAX_STAY_MINUTES:
        return _DEFAULT_STAY_MINUTES
    return stay_minutes


def _moves(places: Sequence[Candidate], day_origin: tuple[float, float] | None) -> list[int]:
    moves: list[int] = []
    from_point = day_origin
    for place in places:
        if from_point is None:
            moves.append(0)
        else:
            moves.append(_estimate_minutes(*from_point, place.lat, place.lng))
        from_point = (place.lat, place.lng)
    return moves


def _origin_point(context: _Context) -> tuple[float, float] | None:
    return None if context.origin is None else (context.origin.lat, context.origin.lng)


# ---------------------------------------------------------------------------
# 공개 함수
# ---------------------------------------------------------------------------


class ViolationKind(StrEnum):
    """위반 종류. 괄호 안은 TRD 3.4의 규칙 번호다."""

    COURSE_COUNT = "course_count"
    """(1) 코스 수가 모자람."""
    DAY_NUMBERS = "day_numbers"
    """(2) `dayNumber`가 1–N 밖이거나 두 번 나옴."""
    MISSING_DAYS = "missing_days"
    """(2) 날짜 N일이 다 있지 않음."""
    PLACES_PER_DAY = "places_per_day"
    """(3) 하루 장소 수가 범위 밖."""
    NOT_CANDIDATE = "not_candidate"
    """(4) 후보에 없는 장소."""
    DUPLICATE = "duplicate"
    """(5) 코스 안에서 같은 장소가 두 번."""
    REQUIRED_MISSING = "required_missing"
    """(6) 꼭 포함 장소가 빠짐."""
    FESTIVAL_DATE = "festival_date"
    """(7) 축제 기간 밖의 날."""
    REST_DAY = "rest_day"
    """(8) 쉬는 요일."""
    KIDS_LATE = "kids_late"
    """(9) 아이 동반인데 20:00을 넘겨 끝남."""
    HOURS = "hours"
    """(10) 방문 시각이 영업시간 밖."""


@dataclass(frozen=True, slots=True)
class Violation:
    """위반 하나. `message`는 Spring이 돌려주는 문장과 같다."""

    kind: ViolationKind
    message: str
    day_number: int | None = None
    """위반이 난 일차 (날짜 모양·꼭 포함 누락은 `None`)."""
    content_id: int | None = None
    """위반한 장소 (하루 장소 수·날짜 모양은 `None`)."""


@dataclass(frozen=True, slots=True)
class DayTimeline:
    """하루 일정의 임시 시각. Spring이 규칙 10·9를 검사할 때 매기는 시각과 같다.

    `content_ids`·`stay_minutes`·`move_minutes`는 `PlaceSlot.index`로 찾는다.
    """

    day_number: int
    date: date
    day_start: time
    content_ids: list[int]
    """그날 장소 (후보에 없는 것과 코스 안에서 이미 나온 것은 빠짐)."""
    stay_minutes: list[int]
    """머무는 시간. Spring처럼 비었거나 30–300분 밖이면 90분."""
    move_minutes: list[int]
    """각 장소로 들어오는 이동 시간 (첫날은 출발지, 다음 날은 전날 마지막 장소부터)."""
    slots: list[Slot]
    """장소·식사 칸. 시각 순서."""


def course_timeline(request: AiCourseRequest, course: Course) -> list[DayTimeline]:
    """코스 하나의 날마다 임시 시각을 매긴다 (자체 점검·보정용).

    `dayNumber` 1–N을 차례로 본다. 같은 `dayNumber`가 여럿이면 처음 것, 없으면 장소 없는 날이다.
    날짜 모양이 맞는 코스라면 `validate`가 검사에 쓰는 시각과 같다.
    """
    context = _context(request)
    seen: set[int] = set()
    previous_last = _origin_point(context)
    timelines: list[DayTimeline] = []
    for day_number in range(1, context.days + 1):
        day = next((d for d in course.days if d.day_number == day_number), None)
        places: list[Candidate] = []
        stays: list[int] = []
        for item in [] if day is None else day.items:
            candidate = context.candidates.get(item.content_id)
            if candidate is None or candidate.content_id in seen:
                continue
            seen.add(candidate.content_id)
            places.append(candidate)
            stays.append(_stay_of(item.stay_minutes))
        moves = _moves(places, previous_last)
        day_start = context.day_start(day_number)
        timelines.append(
            DayTimeline(
                day_number=day_number,
                date=context.start_date + timedelta(days=day_number - 1),
                day_start=day_start,
                content_ids=[p.content_id for p in places],
                stay_minutes=stays,
                move_minutes=moves,
                slots=_layout(day_start, stays, moves),
            )
        )
        if places:
            previous_last = (places[-1].lat, places[-1].lng)
    return timelines


def day_starts(request: AiCourseRequest) -> list[time]:
    """일차별 시작 시각 (첫날은 `startTime`, 그다음 날부터는 `timeOfDay`)."""
    context = _context(request)
    return [context.day_start(number) for number in range(1, context.days + 1)]


def validate(request: AiCourseRequest, response: AiCourseResponse) -> list[str]:
    """응답이 어긴 규칙을 Spring `CourseValidator.validate`와 같은 순서·문장으로 돌려준다.

    빈 목록이면 Spring 검증을 통과한다.
    """
    context = _context(request)
    if len(response.courses) < context.courses:
        return [f"코스는 {context.courses}개가 필요합니다."]
    violations: list[Violation] = []
    for index in range(context.courses):
        _validate_course(index + 1, response.courses[index], context, violations)
    return [v.message for v in violations]


def check_course(request: AiCourseRequest, course: Course, course_number: int) -> list[Violation]:
    """코스 하나가 어긴 규칙 2–10을 `validate`와 같은 순서·문장으로 돌려준다 (자체 점검용).

    `course_number`는 문장 앞의 "코스 N: "에 쓰는 번호다 (1부터).
    `validate`가 응답의 `course_number`번째 코스에 내는 문장과 같다.
    같은 요청으로 여러 번 검사하면 `CourseChecker`가 빠르다.
    """
    violations: list[Violation] = []
    _validate_course(course_number, course, _context(request), violations)
    return violations


@dataclass(frozen=True, slots=True)
class CourseCheck:
    violations: list[Violation]
    """`check_course`와 같은 위반 목록."""
    move_minutes: int
    """날마다 장소로 들어오는 이동 시간의 합(분, Spring 이동 추정). 날짜 모양이 어긋나면 0."""


type _DayKey = tuple[
    str, int, tuple[tuple[int, int | None], ...], tuple[float, float] | None, frozenset[int]
]
type _DayResult = tuple[tuple[Violation, ...], tuple[int, ...], tuple[float, float] | None, int]


class CourseChecker:
    """같은 요청으로 코스를 여러 번 검사할 때 쓴다 (자체 점검·보정).

    요청에서 만든 검사 문맥을 한 번만 만들고, 하루 검사 결과를 기억해 둔다.
    하루 검사는 그날 장소·체류 시간, 전날 마지막 장소, 그날 장소 중 앞날에 이미 나온 것만으로
    정해지므로, 한 날만 바꾼 코스는 그날만 다시 계산한다. 결과는 `check_course`와 같다.
    """

    def __init__(self, request: AiCourseRequest) -> None:
        self._context = _context(request)
        self._days: dict[_DayKey, _DayResult] = {}

    def check(self, course: Course, course_number: int) -> CourseCheck:
        violations: list[Violation] = []
        moves = _validate_course(course_number, course, self._context, violations, self._days)
        return CourseCheck(violations, moves)

    def check_days(self, days: Sequence[Sequence[Item]], course_number: int) -> CourseCheck:
        """`days[d]`가 `d + 1`일차인 코스를 검사한다. 날 수는 여행 일수와 같아야 한다."""
        if len(days) != self._context.days:
            raise ValueError(f"days must have {self._context.days} entries")
        violations: list[Violation] = []
        moves = _check_days(f"코스 {course_number}: ", days, self._context, violations, self._days)
        return CourseCheck(violations, moves)


def _validate_course(
    course_number: int,
    course: Course,
    context: _Context,
    violations: list[Violation],
    cache: dict[_DayKey, _DayResult] | None = None,
) -> int:
    """위반을 `violations`에 더하고, 이동 시간 합을 돌려준다 (날짜 모양이 어긋나면 0)."""
    prefix = f"코스 {course_number}: "
    day_numbers: set[int] = set()
    for day in course.days:
        if not 1 <= day.day_number <= context.days or day.day_number in day_numbers:
            violations.append(
                Violation(
                    ViolationKind.DAY_NUMBERS,
                    f"{prefix}dayNumber는 1~{context.days}이 한 번씩 있어야 합니다.",
                )
            )
            return 0
        day_numbers.add(day.day_number)
    if len(day_numbers) != context.days:
        violations.append(
            Violation(
                ViolationKind.MISSING_DAYS, f"{prefix}날짜 {context.days}일이 모두 있어야 합니다."
            )
        )
        return 0
    days = [day.items for day in sorted(course.days, key=lambda d: d.day_number)]
    return _check_days(prefix, days, context, violations, cache)


def _check_days(
    prefix: str,
    days: Sequence[Sequence[Item]],
    context: _Context,
    violations: list[Violation],
    cache: dict[_DayKey, _DayResult] | None,
) -> int:
    """1일차부터 차례로 규칙 3–10, 끝에 규칙 6. 이동 시간 합을 돌려준다."""
    seen: set[int] = set()
    previous_last = _origin_point(context)
    total_moves = 0
    for index, items in enumerate(days):
        day_number = index + 1
        key: _DayKey | None = None
        if cache is not None:
            key = (
                prefix,
                day_number,
                tuple((item.content_id, item.stay_minutes) for item in items),
                previous_last,
                frozenset(item.content_id for item in items if item.content_id in seen),
            )
            hit = cache.get(key)
            if hit is not None:
                day_violations, added, last, moves = hit
                violations.extend(day_violations)
                seen.update(added)
                total_moves += moves
                if last is not None:
                    previous_last = last
                continue
        day_violations_list: list[Violation] = []
        added_list: list[int] = []
        last, moves = _check_day(
            prefix, day_number, items, seen, added_list, previous_last, context, day_violations_list
        )
        violations.extend(day_violations_list)
        total_moves += moves
        if key is not None and cache is not None:
            cache[key] = (tuple(day_violations_list), tuple(added_list), last, moves)
        if last is not None:
            previous_last = last
    for required_id in context.required_ids:
        if required_id not in seen:
            violations.append(
                Violation(
                    ViolationKind.REQUIRED_MISSING,
                    f"{prefix}꼭 포함할 장소가 빠졌습니다: {required_id}",
                    content_id=required_id,
                )
            )
    return total_moves


def _check_day(
    prefix: str,
    day_number: int,
    items: Sequence[Item],
    seen: set[int],
    added: list[int],
    previous_last: tuple[float, float] | None,
    context: _Context,
    violations: list[Violation],
) -> tuple[tuple[float, float] | None, int]:
    """하루 검사. 그날 마지막 장소(없으면 `None`)와 이동 시간 합을 돌려준다."""
    day_date = context.start_date + timedelta(days=day_number - 1)
    if not context.min_per_day <= len(items) <= context.max_per_day:
        violations.append(
            Violation(
                ViolationKind.PLACES_PER_DAY,
                f"{prefix}{day_number}일차 장소는 "
                f"{context.min_per_day}~{context.max_per_day}곳이어야 합니다 ({len(items)}곳).",
                day_number=day_number,
            )
        )
    places: list[Candidate] = []
    stays: list[int] = []
    for item in items:
        candidate = context.candidates.get(item.content_id)
        if candidate is None:
            violations.append(
                Violation(
                    ViolationKind.NOT_CANDIDATE,
                    f"{prefix}후보에 없는 장소입니다: {item.content_id}",
                    day_number,
                    item.content_id,
                )
            )
            continue
        if candidate.content_id in seen:
            violations.append(
                Violation(
                    ViolationKind.DUPLICATE,
                    f"{prefix}같은 장소가 두 번 들어갔습니다: {candidate.content_id}",
                    day_number,
                    candidate.content_id,
                )
            )
            continue
        seen.add(candidate.content_id)
        added.append(candidate.content_id)
        places.append(candidate)
        stays.append(_stay_of(item.stay_minutes))
        if not candidate.required:
            _check_date(prefix, candidate, day_number, day_date, violations)
    moves = _check_hours(prefix, day_number, places, stays, previous_last, context, violations)
    last = (places[-1].lat, places[-1].lng) if places else None
    return last, moves


def _check_date(
    prefix: str, candidate: Candidate, day_number: int, day: date, violations: list[Violation]
) -> None:
    content_id = candidate.content_id
    if not candidate.runs_on(day):
        violations.append(
            Violation(
                ViolationKind.FESTIVAL_DATE,
                f"{prefix}축제 {content_id}는 {day.isoformat()}에 열리지 않습니다.",
                day_number,
                content_id,
            )
        )
    day_of_week = _DAY_OF_WEEK[day.weekday()]
    if candidate.rest_days is not None and day_of_week[:3] in candidate.rest_days:
        violations.append(
            Violation(
                ViolationKind.REST_DAY,
                f"{prefix}{content_id}는 {day.isoformat()}({day_of_week})에 쉽니다.",
                day_number,
                content_id,
            )
        )


def _check_hours(
    prefix: str,
    day_number: int,
    places: list[Candidate],
    stays: list[int],
    day_origin: tuple[float, float] | None,
    context: _Context,
    violations: list[Violation],
) -> int:
    """규칙 9·10. 이동 시간 합을 돌려준다."""
    moves = _moves(places, day_origin)
    for slot in _layout(context.day_start(day_number), stays, moves):
        if not isinstance(slot, PlaceSlot):
            continue
        candidate = places[slot.index]
        if context.kids and slot.end > _KIDS_LAST_END_MINUTES:
            violations.append(
                Violation(
                    ViolationKind.KIDS_LATE,
                    f"{prefix}아이와 가는 일정은 20:00 전에 끝나야 합니다: {candidate.content_id}",
                    day_number,
                    candidate.content_id,
                )
            )
        if not candidate.required:
            _check_open(prefix, day_number, candidate, slot, violations)
    return sum(moves)


def _check_open(
    prefix: str,
    day_number: int,
    candidate: Candidate,
    slot: PlaceSlot,
    violations: list[Violation],
) -> None:
    # 요청의 openTime·closeTime은 축제면 이미 행사 시작·종료 시각이다
    # (RecommendationWorker.toAiCandidate)
    open_time = candidate.open_time
    close_time = candidate.close_time
    # 모르는 영업시간과 자정을 넘기는 영업(22:00~02:00)은 보지 않는다
    if open_time is None or close_time is None or not close_time > open_time:
        return
    open_minutes = _to_minutes(open_time)
    close_minutes = _to_minutes(close_time)
    last_entry = candidate.last_entry_time
    last_entry_minutes = close_minutes if last_entry is None else _to_minutes(last_entry)
    if slot.start < open_minutes or slot.start > last_entry_minutes or slot.end > close_minutes:
        violations.append(
            Violation(
                ViolationKind.HOURS,
                f"{prefix}{candidate.content_id} 방문 시각 "
                f"{_hhmm(_to_time(slot.start))}~{_hhmm(_to_time(slot.end))}이 "
                f"영업시간 {_hhmm(open_time)}~{_hhmm(close_time)} 밖입니다.",
                day_number,
                candidate.content_id,
            )
        )
