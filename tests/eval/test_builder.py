"""평가 요청 생성: Spring의 후보 고르기·변환을 따르는지."""

from collections import Counter
from datetime import date, time, timedelta
from typing import Any

import pytest

from app.eval.builder import (
    Place,
    Region,
    as_time,
    can_fill,
    candidates_for,
    generate_cases,
    places_per_day,
    rest_days,
    to_candidate,
)

SIDO = Region(1, None, "서울특별시")
JONGNO = Region(11, 1, "종로구")
JUNG = Region(12, 1, "중구")
SEJONG = Region(2, None, "세종특별자치시")
REGIONS = [SIDO, JONGNO, JUNG, SEJONG]
SATURDAY = date(2026, 12, 19)


def place(content_id: int, **changes: Any) -> Place:
    values: dict[str, Any] = {
        "content_id": content_id,
        "content_type": "ATTRACTION",
        "name": f"장소{content_id}",
        "lat": 37.57 + content_id * 0.0001,
        "lng": 126.98,
        "sido_id": 1,
        "region_id": 11,
        "category": "박물관",
        "io": "INDOOR",
        "open_time": time(9, 0),
        "close_time": time(18, 0),
        "rest_days": "NONE",
    }
    return Place(**(values | changes))


def festival(content_id: int, start: date, end: date, **changes: Any) -> Place:
    return place(
        content_id,
        content_type="FESTIVAL",
        event_start_date=start,
        event_end_date=end,
        event_start_time=time(11, 0),
        event_end_time=time(20, 0),
        open_time=None,
        close_time=None,
        **changes,
    )


def pick(places: list[Place], **changes: Any) -> list[int]:
    values: dict[str, Any] = {
        "region": SIDO,
        "start": SATURDAY,
        "end": SATURDAY,
        "indoor": False,
        "required_ids": [],
    }
    return [c.content_id for c in candidates_for(places, **(values | changes))]


# --- 변환 ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "expected"),
    [
        (None, None),
        ("", None),
        ("  ", None),
        ("NONE", []),
        ("MON", ["MON"]),
        ("SUN, MON,TUE", ["MON", "TUE", "SUN"]),
        ("MON,???", ["MON"]),
    ],
)
def test_rest_days_column(column: str | None, expected: list[str] | None) -> None:
    assert rest_days(column) == expected


def test_time_from_driver_value() -> None:
    assert as_time(None) is None
    assert as_time(timedelta(hours=9, minutes=30, seconds=45)) == time(9, 30)
    assert as_time(time(17, 0, 5)) == time(17, 0)


def test_attraction_uses_operating_hours() -> None:
    candidate = to_candidate(
        place(1, lat=37.5701, last_entry_time=time(17, 0), rest_days="MON"), required=True
    )
    assert candidate.model_dump(mode="json", by_alias=True) == {
        "contentId": 1,
        "name": "장소1",
        "lat": 37.5701,
        "lng": 126.98,
        "category": "박물관",
        "io": "INDOOR",
        "openTime": "09:00",
        "closeTime": "18:00",
        "lastEntryTime": "17:00",
        "restDays": ["MON"],
        "eventStartDate": None,
        "eventEndDate": None,
        "required": True,
    }


def test_festival_uses_event_hours_and_period() -> None:
    source = festival(2, SATURDAY, SATURDAY, last_entry_time=time(19, 0), rest_days=None)
    candidate = to_candidate(source, required=False)
    assert (candidate.open_time, candidate.close_time) == (time(11, 0), time(20, 0))
    assert candidate.last_entry_time == time(19, 0)
    assert (candidate.event_start_date, candidate.event_end_date) == (SATURDAY, SATURDAY)
    assert candidate.rest_days is None


def test_event_dates_of_non_festival_are_dropped() -> None:
    candidate = to_candidate(
        place(1, event_start_date=SATURDAY, event_end_date=SATURDAY), required=False
    )
    assert candidate.event_start_date is None
    assert candidate.event_end_date is None


# --- 후보 고르기 -----------------------------------------------------------------


def test_candidates_are_first_40_ids_of_region() -> None:
    places = [place(i) for i in range(60, 0, -1)]
    assert pick(places) == list(range(1, 41))


def test_district_filters_by_region_id_and_sido_by_sido_id() -> None:
    places = [place(1), place(2, region_id=12), place(3, sido_id=2, region_id=2)]
    assert pick(places, region=JONGNO) == [1]
    assert pick(places) == [1, 2]
    assert pick(places, region=SEJONG) == [3]


def test_only_festivals_overlapping_the_trip() -> None:
    day = timedelta(days=1)
    places = [
        festival(1, SATURDAY - 3 * day, SATURDAY - day),
        festival(2, SATURDAY - day, SATURDAY),
        festival(3, SATURDAY + day, SATURDAY + 2 * day),
        festival(4, SATURDAY + 2 * day, SATURDAY + 3 * day),
    ]
    assert pick(places, end=SATURDAY + day) == [2, 3]


def test_indoor_preference_reorders_scores() -> None:
    places = [place(1, io="OUTDOOR"), place(2, io=None), place(3, io="INDOOR")]
    assert pick(places, indoor=True) == [3, 2, 1]
    assert pick(places, indoor=False) == [1, 2, 3]


def test_indoor_score_applies_before_the_pool_is_cut_to_40() -> None:
    places = [place(i, io="OUTDOOR") for i in range(1, 41)] + [place(41, io="INDOOR")]
    assert pick(places, indoor=True) == [41, *range(1, 40)]


def test_pool_is_200_before_scoring() -> None:
    places = [place(i, io="OUTDOOR") for i in range(1, 201)] + [place(201, io="INDOOR")]
    assert 201 not in pick(places, indoor=True)


def test_popularity_decides_the_pool_and_the_top_40() -> None:
    places = [place(i) for i in range(1, 251)] + [place(300, popularity=10)]
    # 풀(200곳)과 40곳 모두 인기 점수가 높은 장소가 먼저다
    assert pick(places)[0] == 300
    assert pick([*places, place(301, popularity=5)])[:2] == [300, 301]
    assert 250 not in pick(places)
    boosted = [*places, *[place(i, popularity=1) for i in range(301, 361)]]
    assert pick(boosted) == [300, *range(301, 340)]


def test_popularity_score_is_capped_at_1000_and_ties_go_to_popularity() -> None:
    places = [
        place(1, popularity=1000),
        place(2, popularity=1500),
        place(3, popularity=2000),
        place(4, popularity=999),
    ]
    assert pick(places) == [3, 2, 1, 4]


def test_popularity_and_indoor_scores_add_up() -> None:
    places = [place(1, io="OUTDOOR", popularity=1000), place(2, io="INDOOR", popularity=500)]
    # 0.4 - 0.15 = 0.25 < 0.2 + 0.15 = 0.35
    assert pick(places, indoor=True) == [2, 1]
    assert pick(places) == [1, 2]


def test_required_is_added_beyond_40_and_marked() -> None:
    places = [place(i) for i in range(1, 251)]
    candidates = candidates_for(
        places, region=SIDO, start=SATURDAY, end=SATURDAY, indoor=False, required_ids=[3, 250]
    )
    ids = [c.content_id for c in candidates]
    # 꼭 포함은 40곳에 들지 않고 더해지며, 풀(200곳) 밖이어도 들어간다
    assert ids == [*range(1, 42), 250]
    assert [c.content_id for c in candidates if c.required] == [3, 250]


# --- 요청 생성 -------------------------------------------------------------------


def world() -> list[Place]:
    return (
        [place(i) for i in range(1, 61)]
        + [place(i, region_id=12, lat=37.56) for i in range(100, 130)]
        + [place(i, sido_id=2, region_id=2, lat=36.48, lng=127.29) for i in range(200, 203)]
    )


def test_same_seed_makes_same_requests() -> None:
    first = generate_cases(world(), REGIONS, count=12, seed=7)
    assert first == generate_cases(list(reversed(world())), REGIONS[::-1], count=12, seed=7)
    assert first != generate_cases(world(), REGIONS, count=12, seed=8)


def test_conditions_are_mixed_evenly() -> None:
    cases = generate_cases(world(), REGIONS, count=40, seed=1)
    requests = [case.request for case in cases]
    assert Counter(r.conditions.days() for r in requests) == {1: 10, 2: 10, 3: 10, 4: 10}
    assert set(Counter(r.conditions.companion for r in requests).values()) == {8}
    assert Counter(r.conditions.pace for r in requests) == {"relaxed": 20, "packed": 20}
    assert sum(any(c.required for c in r.candidates) for r in requests) == 20
    assert Counter(case.sido for case in cases) == {"서울특별시": 20, "세종특별자치시": 20}
    assert {case.area for case in cases} >= {"서울특별시", "세종특별자치시"}


def test_request_matches_what_spring_sends() -> None:
    for case in generate_cases(world(), REGIONS, count=40, seed=3):
        request = case.request
        c = request.conditions
        kids = c.companion == "kids"
        assert request.rules.courses == 3
        assert (request.rules.places_per_day.min, request.rules.places_per_day.max) == (
            places_per_day(c.pace, c.companion)
        )
        assert request.rules.lunch == "11:30-13:30"
        assert request.rules.dinner == "17:30-19:30"
        assert request.rules.no_place_after == ("20:00" if kids else None)
        assert (c.child_age_group is not None) == kids
        assert request.profile.top_categories == []
        assert request.violations == []
        required = [x for x in request.candidates if x.required]
        assert len(required) <= min(2, c.days() * request.rules.places_per_day.max)


def test_origin_is_inside_the_area() -> None:
    for case in generate_cases(world(), REGIONS, count=20, seed=2):
        origin = case.request.conditions.origin
        assert origin is not None
        lats = [p.lat for p in world() if p.sido_id == (1 if case.sido == "서울특별시" else 2)]
        assert min(lats) - 0.01 <= origin.lat <= max(lats) + 0.01


@pytest.mark.parametrize(
    ("pace", "companion", "expected"),
    [
        ("relaxed", "couple", (2, 3)),
        ("packed", "alone", (4, 5)),
        ("relaxed", "kids", (1, 2)),
        ("packed", "kids", (3, 4)),
    ],
)
def test_places_per_day(pace: str, companion: str, expected: tuple[int, int]) -> None:
    assert places_per_day(pace, companion) == expected


# --- 장소가 적은 지역 --------------------------------------------------------------


def test_region_with_few_places() -> None:
    cases = generate_cases(world(), REGIONS, count=40, seed=1)
    sejong = [case for case in cases if case.sido == "세종특별자치시"]
    for case in sejong:
        days = case.request.conditions.days()
        assert len(case.request.candidates) == 3
        # Spring은 하루 2곳이 안 되면 AI를 부르지 않는다
        assert case.spring_skips == (2 * days > 3)
        assert case.fillable == (days * case.request.rules.places_per_day.min <= 3)
    assert {case.spring_skips for case in sejong} == {True, False}


def test_no_places_at_all() -> None:
    with pytest.raises(ValueError, match="장소"):
        generate_cases([], REGIONS, count=1, seed=1)


def test_can_fill_counts_open_days() -> None:
    case = generate_cases(world(), REGIONS, count=1, seed=1)[0]
    request = case.request.model_copy(
        update={
            "conditions": case.request.conditions.model_copy(
                update={"start_date": SATURDAY, "end_date": SATURDAY + timedelta(days=1)}
            ),
            "rules": case.request.rules.model_copy(
                update={
                    "places_per_day": case.request.rules.places_per_day.model_copy(
                        update={"min": 2, "max": 3}
                    )
                }
            ),
        }
    )

    def with_candidates(*places: Place) -> bool:
        candidates = [to_candidate(p, required=False) for p in places]
        return can_fill(request.model_copy(update={"candidates": candidates}))

    assert with_candidates(*[place(i) for i in range(1, 5)])
    assert not with_candidates(*[place(i) for i in range(1, 4)])
    # 4곳이어도 셋이 토요일에 쉬면 토요일 2곳을 채울 수 없다
    assert not with_candidates(place(1), *[place(i, rest_days="SAT") for i in range(2, 5)])
    assert with_candidates(place(1), place(2), *[place(i, rest_days="SAT") for i in range(3, 5)])
