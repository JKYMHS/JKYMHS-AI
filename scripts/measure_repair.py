"""자체 점검·보정(T3-4) 측정: 무작위 요청과 일부러 깨진 코스로 보정 전·후 위반을 센다.

    uv run python -m scripts.measure_repair --requests 2000 --seed 1

- 요청: 지역·후보(영업시간·쉬는 요일·축제·꼭 포함)·기간(1–4일)·동행(아이 포함)·하루 장소 수를
  무작위로 만든다. 출발지는 지역 안의 무작위 지점이다.
- 코스: 임시 구성(`nearest.plan`) 결과에 무작위 손상(꼭 포함 빼기, 후보 밖·중복 넣기, 쉬는 날로
  옮기기, 장소 수 늘리기·줄이기, 긴 체류, 순서 섞기, dayNumber 깨기)을 1–3개 가하거나,
  LLM이 규칙을 모르고 짠 것처럼 후보에서 무작위로 고른 코스로 바꾼다.
- 출력: 보정 전·후 위반 수, 위반 종류별 해소율, 첫 검증 통과율(코스별, 응답별), 보정 시간.

테스트가 아니다. 결과는 PR 본문에 적는다. `random_case`는 테스트(`tests/compose`)도 쓴다.
"""

import argparse
import random
import statistics
import time
from collections import Counter
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from app.compose.nearest import load_texts as load_stub_texts
from app.compose.nearest import plan
from app.compose.repair import repair
from app.contract import AiCourseRequest, AiCourseResponse, Course, Day, Item
from app.rules import ViolationKind, validate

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


def random_request(rng: random.Random, request_id: int = 1) -> AiCourseRequest:
    center = rng.choice(_REGIONS)
    start = date(2026, 12, 1) + timedelta(days=rng.randint(0, 60))
    days = rng.randint(1, 4)
    trip = [start + timedelta(days=d) for d in range(days)]
    per_day = rng.choice([(2, 3), (3, 4), (2, 4)])
    pool_size = rng.choice([days * per_day[1] + 2, 30, 60, 120])
    candidates = [_candidate(rng, 1000 + i, center, trip) for i in range(pool_size)]
    for c in rng.sample(candidates, rng.choice([0, 0, 1, 2])):
        c["required"] = True
    companion = rng.choice(_COMPANIONS)
    return AiCourseRequest.model_validate(
        {
            "requestId": request_id,
            "conditions": {
                "startDate": start.isoformat(),
                "endDate": trip[-1].isoformat(),
                "startTime": _hhmm(rng.randrange(8 * 60, 15 * 60, 30)),
                "companion": companion,
                "childAgeGroup": "ELEMENTARY" if companion == "kids" else None,
                "pace": rng.choice(["relaxed", "packed"]),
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


def random_case(rng: random.Random, request_id: int = 1) -> tuple[AiCourseRequest, list[Course]]:
    """무작위 요청 하나와 일부러 깨뜨린 코스 3개."""
    req = random_request(rng, request_id)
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


# --- 측정 ---------------------------------------------------------------------


def _percent(part: int, whole: int) -> str:
    return "-" if whole == 0 else f"{100 * part / whole:.1f}%"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--requests", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    rng = random.Random(args.seed)

    before_kinds: Counter[ViolationKind] = Counter()
    after_kinds: Counter[ViolationKind] = Counter()
    courses = broken = clean_before = clean_after = 0
    responses_ok_before = responses_ok_after = 0
    never_worse = required_kept = required_all = 0
    latencies: list[float] = []
    for n in range(args.requests):
        req, originals = random_case(rng, n + 1)
        repaired: list[Course] = []
        for index, course in enumerate(originals):
            started = time.perf_counter()
            result = repair(req, course, index)
            latencies.append((time.perf_counter() - started) * 1000)
            repaired.append(result.course)
            courses += 1
            broken += bool(result.violations_before)
            clean_before += not result.violations_before
            clean_after += not result.violations_after
            before_kinds.update(v.kind for v in result.violations_before)
            after_kinds.update(v.kind for v in result.violations_after)
            never_worse += len(result.violations_after) <= len(result.violations_before)
            required = {c.content_id for c in req.candidates if c.required}
            in_course = {i.content_id for d in result.course.days for i in d.items}
            in_original = {i.content_id for d in course.days for i in d.items}
            required_kept += (required & in_original) <= in_course
            required_all += required <= in_course
        responses_ok_before += not validate(req, AiCourseResponse(courses=originals))
        responses_ok_after += not validate(req, AiCourseResponse(courses=repaired))

    total_before = sum(before_kinds.values())
    total_after = sum(after_kinds.values())
    print(f"요청 {args.requests}건, 코스 {courses}개 (seed {args.seed})")
    print(f"위반 있는 코스: {broken} ({_percent(broken, courses)})")
    print(
        f"위반 수: 보정 전 {total_before} → 보정 후 {total_after} "
        f"(해소 {_percent(total_before - total_after, total_before)})"
    )
    print(
        f"첫 검증 통과율(코스별): {_percent(clean_before, courses)} → "
        f"{_percent(clean_after, courses)}"
    )
    print(
        f"첫 검증 통과율(응답 3코스): {_percent(responses_ok_before, args.requests)} → "
        f"{_percent(responses_ok_after, args.requests)}"
    )
    print(f"위반 수가 늘지 않은 코스: {_percent(never_worse, courses)}")
    print(f"원래 있던 꼭 포함 장소를 지킨 코스: {_percent(required_kept, courses)}")
    print(f"보정 후 꼭 포함 장소가 모두 있는 코스: {_percent(required_all, courses)}")
    print()
    print("| 위반 종류 | 보정 전 | 보정 후 | 해소율 |")
    print("|---|---:|---:|---:|")
    for kind in ViolationKind:
        b, a = before_kinds[kind], after_kinds[kind]
        if b or a:
            print(f"| {kind.value} | {b} | {a} | {_percent(b - a, b) if b else '-'} |")
    print()
    latencies.sort()
    print(
        f"보정 시간(ms, 코스 하나): p50 {statistics.median(latencies):.1f}, "
        f"p95 {latencies[int(len(latencies) * 0.95)]:.1f}, max {latencies[-1]:.1f}"
    )


if __name__ == "__main__":
    main()
