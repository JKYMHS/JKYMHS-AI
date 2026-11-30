"""자체 점검·보정 테스트·측정용 무작위 사례 (T3-4).

- 요청: 지역·후보(영업시간·쉬는 요일·축제·꼭 포함)·기간(1–4일)·동행(아이 포함)·페이스를
  무작위로 만든다. 하루 장소 수는 Spring이 보내는 값과 같다. 출발지는 지역 안의 무작위 지점이다.
- 코스: 임시 구성(`nearest.plan`) 결과에 무작위 손상(꼭 포함 빼기, 후보 밖·중복 넣기, 쉬는 날로
  옮기기, 장소 수 늘리기·줄이기, 긴 체류, 순서 섞기, dayNumber 깨기)을 1–3개 가하거나,
  LLM이 규칙을 모르고 짠 것처럼 후보에서 무작위로 고른 코스로 바꾼다.

`tests/compose/test_repair.py`와 `scripts/measure_repair.py`가 함께 쓴다.
"""

import random
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from app.compose.nearest import load_texts as load_stub_texts
from app.compose.nearest import plan
from app.contract import AiCourseRequest, Course, Day, Item

_REGIONS = [(37.5735, 126.9790), (35.1587, 129.1604), (35.8562, 129.2247), (33.4996, 126.5312)]
_CATEGORIES = ["궁", "박물관", "미술관", "공원", "전망대", "시장", "사찰", "해수욕장", "축제"]
_WEEKDAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
_TIME_OF_DAY = ["early", "morning", "afternoon"]
_COMPANIONS = ["alone", "couple", "friends", "kids", "parents"]


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _candidate(
    rng: random.Random, content_id: int, center: tuple[float, float], trip: list[date]
) -> dict[str, Any]:
    lat = center[0] + rng.uniform(-0.04, 0.04)
    lng = center[1] + rng.uniform(-0.05, 0.05)
    festival = rng.random() < 0.1
    open_time: str | None = None
    close_time: str | None = None
    last_entry: str | None = None
    rest_days: list[str] | None
    event_start: str | None = None
    event_end: str | None = None
    if festival:
        start = trip[0] + timedelta(days=rng.randint(-3, len(trip)))
        end = start + timedelta(days=rng.randint(0, 3))
        event_start, event_end = start.isoformat(), end.isoformat()
        rest_days = None
        if rng.random() < 0.5:
            open_time, close_time = _hhmm(rng.choice([10, 11, 14]) * 60), _hhmm(21 * 60)
    else:
        roll = rng.random()
        if roll < 0.35:
            pass  # 영업시간 모름
        elif roll < 0.85:
            open_minutes = rng.choice([9, 10]) * 60
            close_minutes = rng.choice([17, 18, 21]) * 60
            open_time, close_time = _hhmm(open_minutes), _hhmm(close_minutes)
            if rng.random() < 0.4:
                last_entry = _hhmm(close_minutes - 60)
        else:  # 좁은 영업시간
            open_minutes = rng.choice([11, 13, 14, 18]) * 60
            open_time = _hhmm(open_minutes)
            close_time = _hhmm(open_minutes + rng.choice([120, 180, 240]))
        roll = rng.random()
        if roll < 0.4:
            rest_days = []
        elif roll < 0.6:
            rest_days = None
        else:
            rest_days = rng.sample(_WEEKDAYS, rng.choice([1, 1, 2]))
    return {
        "contentId": content_id,
        "name": f"장소{content_id}",
        "lat": lat,
        "lng": lng,
        "category": "축제" if festival else rng.choice(_CATEGORIES[:-1]),
        "io": rng.choice(["INDOOR", "OUTDOOR", "MIXED"]),
        "openTime": open_time,
        "closeTime": close_time,
        "lastEntryTime": last_entry,
        "restDays": rest_days,
        "eventStartDate": event_start,
        "eventEndDate": event_end,
        "required": False,
    }


# Spring `RecommendationWorker`의 하루 장소 수: (페이스, 아이 동반) → (최소, 최대)
PLACES_PER_DAY: dict[tuple[str, bool], tuple[int, int]] = {
    ("relaxed", False): (2, 3),
    ("packed", False): (4, 5),
    ("relaxed", True): (1, 2),
    ("packed", True): (3, 4),
}


def random_request(
    rng: random.Random,
    request_id: int = 1,
    *,
    days: int | None = None,
    pace: str | None = None,
    companion: str | None = None,
    pool_size: int | None = None,
) -> AiCourseRequest:
    """무작위 요청. 키워드 인자를 주면 그 값으로 고정한다."""
    center = rng.choice(_REGIONS)
    start = date(2026, 12, 1) + timedelta(days=rng.randint(0, 60))
    days = rng.randint(1, 4) if days is None else days
    trip = [start + timedelta(days=d) for d in range(days)]
    companion = rng.choice(_COMPANIONS) if companion is None else companion
    pace = rng.choice(["relaxed", "packed"]) if pace is None else pace
    per_day = PLACES_PER_DAY[(pace, companion == "kids")]
    if pool_size is None:
        pool_size = rng.choice([days * per_day[1] + 2, 41, 60, 120])
    candidates = [_candidate(rng, 1000 + i, center, trip) for i in range(pool_size)]
    for c in rng.sample(candidates, rng.choice([0, 0, 1, 2])):
        c["required"] = True
    return AiCourseRequest.model_validate(
        {
            "requestId": request_id,
            "conditions": {
                "startDate": start.isoformat(),
                "endDate": trip[-1].isoformat(),
                "startTime": _hhmm(rng.randrange(8 * 60, 15 * 60, 30)),
                "companion": companion,
                "childAgeGroup": "ELEMENTARY" if companion == "kids" else None,
                "pace": pace,
                "indoor": rng.random() < 0.3,
                "timeOfDay": rng.choice(_TIME_OF_DAY),
                "origin": {
                    "lat": center[0] + rng.uniform(-0.05, 0.05),
                    "lng": center[1] + rng.uniform(-0.05, 0.05),
                },
            },
            "profile": {"topCategories": []},
            "candidates": candidates,
            "rules": {
                "courses": 3,
                "placesPerDay": {"min": per_day[0], "max": per_day[1]},
                "lunch": "11:30-13:30",
                "dinner": "17:30-19:30",
                "noPlaceAfter": "20:00" if companion == "kids" else None,
            },
            "violations": [],
        }
    )


# --- 코스 손상 ------------------------------------------------------------------

type _Days = list[list[Item]]


def _item(content_id: int, stay: int | None = 90) -> Item:
    return Item(content_id=content_id, stay_minutes=stay, reason="이유")


def _drop_required(rng: random.Random, req: AiCourseRequest, days: _Days) -> None:
    required = {c.content_id for c in req.candidates if c.required}
    for items in days:
        items[:] = [i for i in items if i.content_id not in required]


def _add_unknown(rng: random.Random, req: AiCourseRequest, days: _Days) -> None:
    rng.choice(days).insert(0, _item(rng.randint(1, 999)))


def _duplicate(rng: random.Random, req: AiCourseRequest, days: _Days) -> None:
    placed = [i for items in days for i in items]
    if placed:
        rng.choice(days).append(rng.choice(placed))


def _to_closed_day(rng: random.Random, req: AiCourseRequest, days: _Days) -> None:
    start = req.conditions.start_date
    closed = []
    for c in req.candidates:
        for d in range(len(days)):
            day = start + timedelta(days=d)
            if (c.rest_days and _WEEKDAYS[day.weekday()] in c.rest_days) or not c.runs_on(day):
                closed.append((c.content_id, d))
    if closed:
        content_id, d = rng.choice(closed)
        for items in days:
            items[:] = [i for i in items if i.content_id != content_id]
        days[d].insert(rng.randint(0, len(days[d])), _item(content_id))


def _overfill(rng: random.Random, req: AiCourseRequest, days: _Days) -> None:
    used = {i.content_id for items in days for i in items}
    free = [c.content_id for c in req.candidates if c.content_id not in used]
    for content_id in rng.sample(free, min(len(free), rng.randint(1, 3))):
        rng.choice(days).append(_item(content_id))


def _underfill(rng: random.Random, req: AiCourseRequest, days: _Days) -> None:
    items = rng.choice(days)
    del items[: rng.randint(1, max(1, len(items)))]


def _long_stays(rng: random.Random, req: AiCourseRequest, days: _Days) -> None:
    for items in days:
        items[:] = [
            i.model_copy(update={"stay_minutes": rng.choice([180, 240, 300])}) for i in items
        ]


def _shuffle(rng: random.Random, req: AiCourseRequest, days: _Days) -> None:
    for items in days:
        rng.shuffle(items)


_MUTATIONS: list[Callable[[random.Random, AiCourseRequest, _Days], None]] = [
    _drop_required,
    _add_unknown,
    _duplicate,
    _to_closed_day,
    _overfill,
    _underfill,
    _long_stays,
    _shuffle,
]


def _random_days(rng: random.Random, req: AiCourseRequest) -> _Days:
    """규칙을 모르고 후보에서 무작위로 고른 코스 (꼭 포함은 넣는다)."""
    n_days = req.conditions.days()
    per_day = req.rules.places_per_day
    ids = [c.content_id for c in req.candidates]
    rng.shuffle(ids)
    required = [c.content_id for c in req.candidates if c.required]
    pool = required + [i for i in ids if i not in required]
    days: _Days = []
    for _ in range(n_days):
        count = rng.randint(per_day.min, per_day.max)
        days.append(
            [_item(pool.pop(0), rng.choice([60, 90, 120, 150])) for _ in range(count) if pool]
        )
    return days


def random_case(
    rng: random.Random, request_id: int = 1, **fixed: Any
) -> tuple[AiCourseRequest, list[Course]]:
    """무작위 요청 하나와 일부러 깨뜨린 코스 3개. `fixed`는 `random_request`의 키워드 인자."""
    req = random_request(rng, request_id, **fixed)
    base = plan(req, load_stub_texts())
    courses: list[Course] = []
    for course in base.courses:
        if rng.random() < 0.3:
            days = _random_days(rng, req)
        else:
            days = [list(d.items) for d in sorted(course.days, key=lambda d: d.day_number)]
            for mutate in rng.sample(_MUTATIONS, rng.randint(1, 3)):
                mutate(rng, req, days)
        numbers = list(range(1, len(days) + 1))
        if rng.random() < 0.05 and len(days) > 1:
            numbers[-1] = numbers[0]  # dayNumber 깨기
        courses.append(
            Course(
                title=course.title,
                summary=course.summary,
                days=[
                    Day(day_number=n, items=items) for n, items in zip(numbers, days, strict=True)
                ],
            )
        )
    return req, courses
