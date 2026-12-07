"""장소에서 Spring이 보내는 것과 같은 `AiCourseRequest`를 만든다 (평가용).

기준은 Spring 코드다 (`JKYMHS-Backend` `develop`):

- 후보 풀: `content/repository/ContentRepository.findCandidatePool`
  (관광지 + 기간이 겹치는 축제, 지역, `popularity_score DESC, id`, 200곳)
- 점수·40곳·꼭 포함: `recommendation/service/CandidateService`
- 후보·조건·규칙 변환: `recommendation/service/RecommendationWorker`
- `rest_days` 열: `content/service/RestDays`

인기 점수(`contents.popularity_score`)는 장소의 열이므로 Spring과 같이 쓴다. 사용자 테이블을
읽지 않으므로 취향·여행 스타일 점수와 감점(다시 추천)은 없다고 본다. 그래서 점수는
`min(인기, 1000) / 1000 × 0.4`에 실내 선호(±0.15)를 더한 값이고, 같은 점수는 인기 점수 높은 순,
그다음 `contentid` 순이다. 영업시간·쉬는 요일·축제 기간은 Spring이 적재할 때
`contents`에 해석해 둔 열을 그대로 쓴다.

`allowOverPace`(꼭 포함이 많을 때 하루 최대를 올림)는 모사하지 않는다. 꼭 포함 장소는 `일수 ×
하루 최대 장소 수` 이하(최대 2곳)로 제한하므로 올릴 일이 없다.

같은 장소 목록과 `seed`면 같은 요청이 나온다.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, time, timedelta
from typing import Any

from app.compose.nearest import is_open_on
from app.contract import AiCourseRequest, Candidate

POOL_SIZE = 200
"""`recommendation.candidate-pool-size`"""
CANDIDATE_LIMIT = 40
"""`recommendation.candidate-limit`"""
_POPULARITY_WEIGHT = 0.4
_INDOOR_BONUS = 0.15
_MIN_CANDIDATES_PER_DAY = 2

_WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
_DAYS = (1, 2, 3, 4)
_COMPANIONS = ("alone", "couple", "friends", "kids", "parents")
_PACES = ("relaxed", "packed")
_CHILD_AGES = ("INFANT", "ELEMENTARY", "TEEN")

# 실행한 날과 관계없이 같은 seed가 같은 요청이 되도록 여행 날짜의 기준을 고정한다.
_BASE_DATE = date(2026, 12, 5)
_DATE_SPAN_DAYS = 56
_ORIGIN_JITTER_DEGREES = 0.005


@dataclass(frozen=True, slots=True)
class Region:
    id: int
    parent_id: int | None
    """`None`이면 시·도."""
    name: str


@dataclass(frozen=True, slots=True)
class Place:
    """`contents` 한 행에서 추천에 쓰는 값. 삭제되지 않은 관광지·축제만 담는다."""

    content_id: int
    content_type: str
    name: str
    lat: float
    lng: float
    sido_id: int | None
    region_id: int | None
    category: str | None = None
    """소분류(`lcls3`) 이름."""
    io: str | None = None
    event_start_date: date | None = None
    event_end_date: date | None = None
    event_start_time: time | None = None
    event_end_time: time | None = None
    open_time: time | None = None
    close_time: time | None = None
    last_entry_time: time | None = None
    rest_days: str | None = None
    """`"MON,TUE"` / `"NONE"`(쉬는 날 없음) / `None`(모름)."""
    popularity: int = 0
    """`popularity_score` (0~1000)."""


@dataclass(frozen=True, slots=True)
class Case:
    sido: str
    area: str
    """시·군·구 이름. 시·도 전체면 시·도 이름."""
    request: AiCourseRequest
    spring_skips: bool
    """후보가 하루 2곳도 안 되어 Spring이 AI를 부르지 않는 요청."""
    fillable: bool
    """후보로 모든 날의 최소 장소 수를 채울 수 있는지."""


def as_time(value: timedelta | time | None) -> time | None:
    """MySQL `TIME` 값(드라이버는 `timedelta`)을 분까지의 시각으로 (계약은 `HH:mm`)."""
    if value is None:
        return None
    if isinstance(value, time):
        return time(value.hour, value.minute)
    minutes = int(value.total_seconds()) // 60 % (24 * 60)
    return time(minutes // 60, minutes % 60)


def rest_days(column: str | None) -> list[str] | None:
    """`RestDays.fromColumn` 뒤 `RecommendationWorker.toAiCandidate` (요일 순)."""
    if column is None or not column.strip():
        return None
    tokens = {token.strip() for token in column.split(",")}
    return [day for day in _WEEKDAYS if day in tokens]


def to_candidate(place: Place, *, required: bool) -> Candidate:
    """`RecommendationWorker.toAiCandidate`. 축제는 영업시간 자리에 행사 시각이 들어간다."""
    festival = place.content_type == "FESTIVAL"
    return Candidate.model_validate(
        {
            "contentId": place.content_id,
            "name": place.name,
            "lat": place.lat,
            "lng": place.lng,
            "category": place.category,
            "io": place.io,
            "openTime": place.event_start_time if festival else place.open_time,
            "closeTime": place.event_end_time if festival else place.close_time,
            "lastEntryTime": place.last_entry_time,
            "restDays": rest_days(place.rest_days),
            "eventStartDate": place.event_start_date if festival else None,
            "eventEndDate": place.event_end_date if festival else None,
            "required": required,
        }
    )


def places_per_day(pace: str, companion: str) -> tuple[int, int]:
    """`RecommendationWorker.placesPerDay`."""
    low, high = (4, 5) if pace == "packed" else (2, 3)
    if companion == "kids":
        low, high = max(1, low - 1), high - 1
    return low, high


def _in_region(place: Place, region: Region) -> bool:
    if region.parent_id is None:
        return place.sido_id == region.id
    return place.region_id == region.id


def _visitable(place: Place, region: Region, start: date, end: date) -> bool:
    """후보 풀의 조건 (`findCandidatePool`의 `where`)."""
    if not _in_region(place, region):
        return False
    if place.content_type != "FESTIVAL":
        return place.content_type == "ATTRACTION"
    if place.event_start_date is None or place.event_end_date is None:
        return False
    return place.event_start_date <= end and place.event_end_date >= start


def candidates_for(
    places: Sequence[Place],
    *,
    region: Region,
    start: date,
    end: date,
    indoor: bool,
    required_ids: Sequence[int],
) -> list[Candidate]:
    """`CandidateService.rank`: 풀 200곳 → 점수 순 40곳 + 꼭 포함."""

    def order(place: Place) -> tuple[float, int, int]:
        score = min(place.popularity, 1000) / 1000.0 * _POPULARITY_WEIGHT
        if indoor and place.io == "INDOOR":
            score += _INDOOR_BONUS
        elif indoor and place.io == "OUTDOOR":
            score -= _INDOOR_BONUS
        return -score, -place.popularity, place.content_id

    pool = sorted(
        (p for p in places if _visitable(p, region, start, end)),
        key=lambda p: (-p.popularity, p.content_id),
    )[:POOL_SIZE]
    required = set(required_ids)
    top = sorted((p for p in pool if p.content_id not in required), key=order)[:CANDIDATE_LIMIT]
    wanted = [p for p in places if p.content_id in required]
    return [
        to_candidate(p, required=p.content_id in required) for p in sorted(top + wanted, key=order)
    ]


def can_fill(request: AiCourseRequest) -> bool:
    """후보를 날마다 한 번씩만 써서 모든 날의 최소 장소 수를 채울 수 있는지 (이분 매칭).

    쉬는 요일과 축제 기간만 본다. 영업시간·20시 제한 때문에 못 채우는 경우는 가리지 않는다.
    """
    conditions = request.conditions
    dates = [conditions.start_date + timedelta(days=i) for i in range(conditions.days())]
    slots = [day for day in dates for _ in range(request.rules.places_per_day.min)]
    owner: dict[int, int] = {}  # 후보 번호 → 칸 번호

    def assign(slot: int, seen: set[int]) -> bool:
        for i, candidate in enumerate(request.candidates):
            if i in seen or not (candidate.required or is_open_on(candidate, slots[slot])):
                continue
            seen.add(i)
            if i not in owner or assign(owner[i], seen):
                owner[i] = slot
                return True
        return False

    return all(assign(slot, set()) for slot in range(len(slots)))


def _balanced[T](values: Sequence[T], count: int, rng: random.Random) -> list[T]:
    """값이 고르게(차이 1 이하) 섞인 목록."""
    result: list[T] = []
    while len(result) < count:
        block = list(values)
        rng.shuffle(block)
        result += block
    return result[:count]


def generate_cases(
    places: Sequence[Place], regions: Sequence[Region], *, count: int, seed: int
) -> list[Case]:
    """지역(시·도)·시·도 전체/시·군·구·일수·동행·페이스·꼭 포함 유무가 고르게 섞인 요청."""
    rng = random.Random(seed)
    places = sorted(places, key=lambda p: p.content_id)
    by_id = {r.id: r for r in regions}
    used = {p.sido_id for p in places}
    sidos = sorted((r for r in regions if r.parent_id is None and r.id in used), key=lambda r: r.id)
    if not sidos:
        raise ValueError("지역에 속한 관광지·축제 장소가 없습니다.")
    district_ids = {p.region_id for p in places}
    districts: dict[int, list[Region]] = {}
    for region in sorted(regions, key=lambda r: r.id):
        if region.parent_id is not None and region.id in district_ids:
            districts.setdefault(region.parent_id, []).append(region)

    mixed: dict[str, list[Any]] = {
        "sido": _balanced(sidos, count, rng),
        "whole": _balanced((True, False), count, rng),
        "days": _balanced(_DAYS, count, rng),
        "companion": _balanced(_COMPANIONS, count, rng),
        "pace": _balanced(_PACES, count, rng),
        "required": _balanced((True, False), count, rng),
    }
    cases: list[Case] = []
    for number in range(count):
        pick = {key: values[number] for key, values in mixed.items()}
        sido: Region = pick["sido"]
        days: int = pick["days"]
        companion: str = pick["companion"]
        pace: str = pick["pace"]
        inside = districts.get(sido.id)
        region = sido if pick["whole"] or not inside else rng.choice(inside)
        start = _BASE_DATE + timedelta(days=rng.randrange(_DATE_SPAN_DAYS))
        end = start + timedelta(days=days - 1)
        indoor = rng.random() < 0.25
        low, high = places_per_day(pace, companion)

        visitable = [p for p in places if _visitable(p, region, start, end)]
        required_ids: list[int] = []
        if pick["required"] and visitable:
            wanted = min(rng.randint(1, 2), days * high, len(visitable))
            required_ids = [p.content_id for p in rng.sample(visitable, wanted)]

        # 출발지: 지역 안의 아무 장소 근처. 축제만 있고 기간이 안 맞는 지역은 지역의 장소 전체에서.
        anchor = rng.choice(visitable or [p for p in places if _in_region(p, region)])
        jitter = _ORIGIN_JITTER_DEGREES
        request = AiCourseRequest.model_validate(
            {
                "requestId": number + 1,
                "conditions": {
                    "startDate": start,
                    "endDate": end,
                    "startTime": "10:00",
                    "companion": companion,
                    "childAgeGroup": rng.choice(_CHILD_AGES) if companion == "kids" else None,
                    "pace": pace,
                    "indoor": indoor,
                    "timeOfDay": "morning",
                    "origin": {
                        "lat": anchor.lat + rng.uniform(-jitter, jitter),
                        "lng": anchor.lng + rng.uniform(-jitter, jitter),
                    },
                },
                "profile": {"topCategories": []},
                "candidates": candidates_for(
                    places,
                    region=region,
                    start=start,
                    end=end,
                    indoor=indoor,
                    required_ids=required_ids,
                ),
                "rules": {
                    "courses": 3,
                    "placesPerDay": {"min": low, "max": high},
                    "lunch": "11:30-13:30",
                    "dinner": "17:30-19:30",
                    "noPlaceAfter": "20:00" if companion == "kids" else None,
                },
            }
        )
        parent = by_id[region.parent_id] if region.parent_id is not None else region
        cases.append(
            Case(
                sido=parent.name,
                area=region.name,
                request=request,
                spring_skips=len(request.candidates) < _MIN_CANDIDATES_PER_DAY * days,
                fillable=can_fill(request),
            )
        )
    return cases
