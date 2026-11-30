"""자체 점검·보정 테스트 (TRD 5.4).

위반 종류마다 일부러 깨진 코스를 만들어 고쳐지는지 본다. 판정은 `app.rules`가 한다.
장소 좌표·시각 계산은 `tests.rules.helpers`를 따른다: 장소 n은 출발지에서 북쪽으로 n × 111m,
이웃한 장소 사이는 걸어서 2분이다.
"""

import math
import random
from datetime import time, timedelta
from typing import Any

import pytest

from app.compose import repair as repair_module
from app.compose.repair import RepairKind, RepairResult, repair
from app.contract import AiCourseRequest, AiCourseResponse, Course
from app.rules import CourseChecker, ViolationKind, check_course, validate
from tests.compose.cases import random_case
from tests.rules.helpers import MONDAY, course, day, festival, place, request


def _course(*days: dict[str, Any]) -> Course:
    return Course.model_validate(course(*days))


def _items(*specs: tuple[int, int]) -> dict[str, Any]:
    """첫째 날, (장소, 체류 시간) 목록."""
    return {
        "dayNumber": 1,
        "items": [{"contentId": i, "stayMinutes": s, "reason": "이유"} for i, s in specs],
    }


def _ids(result: RepairResult) -> list[list[int]]:
    return [[item.content_id for item in d.items] for d in result.course.days]


def _kinds(result: RepairResult) -> set[ViolationKind]:
    return {v.kind for v in result.violations_before}


def _fixed(result: RepairResult) -> None:
    assert result.violations_before
    assert result.violations_after == []


# --- 위반이 없는 코스 ---------------------------------------------------------


def test_clean_course_is_returned_as_is() -> None:
    req = request([place(1), place(2), place(3)], min_per_day=2, max_per_day=3)
    original = _course(day(1, 1, 2, 3))

    result = repair(req, original, 0)

    assert result.course is original
    assert result.violations_before == []
    assert result.violations_after == []
    assert result.applied == []


# --- 1. 후보 밖·중복 -----------------------------------------------------------


def test_removes_unknown_and_duplicate_places() -> None:
    req = request([place(1), place(2), place(3)], min_per_day=2, max_per_day=3)

    result = repair(req, _course(day(1, 1, 1, 99, 2)), 0)

    assert _kinds(result) >= {ViolationKind.DUPLICATE, ViolationKind.NOT_CANDIDATE}
    _fixed(result)
    assert _ids(result) == [[1, 2]]
    assert RepairKind.REMOVE_INVALID in result.applied


def test_violation_messages_use_course_number() -> None:
    req = request([place(1), place(2)], min_per_day=1, max_per_day=3)

    result = repair(req, _course(day(1, 1, 99)), 2)

    assert [v.message for v in result.violations_before] == ["코스 3: 후보에 없는 장소입니다: 99"]


# --- 2. 꼭 포함 누락 -----------------------------------------------------------


def test_inserts_missing_required_place_where_travel_grows_least() -> None:
    req = request([place(1), place(2), place(3, required=True)], min_per_day=2, max_per_day=3)

    result = repair(req, _course(day(1, 1, 2)), 0)

    assert _kinds(result) == {ViolationKind.REQUIRED_MISSING}
    _fixed(result)
    assert _ids(result) == [[1, 2, 3]]
    assert result.applied == [RepairKind.INSERT_REQUIRED]


def test_inserts_required_on_day_with_room() -> None:
    req = request(
        [place(1), place(2), place(3), place(4), place(5, required=True)],
        min_per_day=2,
        max_per_day=2,
        days=2,
    )

    result = repair(req, _course(day(1, 1, 2), day(2, 3)), 0)

    _fixed(result)
    assert 5 in _ids(result)[1]


# --- 3. 쉬는 요일·축제 기간 밖 --------------------------------------------------


def test_moves_rest_day_place_to_another_day() -> None:
    candidates = [place(i) for i in (1, 2, 3, 4, 6)] + [place(5, rest_days=["MON"])]
    req = request(candidates, min_per_day=2, max_per_day=3, days=2)

    result = repair(req, _course(day(1, 5, 1), day(2, 2, 3)), 0)

    assert ViolationKind.REST_DAY in _kinds(result)
    _fixed(result)
    assert 5 not in _ids(result)[0]
    assert 5 in _ids(result)[1]
    assert RepairKind.MOVE_CLOSED in result.applied


def test_moves_festival_into_its_period() -> None:
    tuesday = MONDAY + timedelta(days=1)
    candidates = [place(i) for i in (1, 2, 3, 4)] + [festival(7, tuesday, tuesday)]
    req = request(candidates, min_per_day=2, max_per_day=3, days=2)

    result = repair(req, _course(day(1, 7, 1), day(2, 2, 3)), 0)

    assert ViolationKind.FESTIVAL_DATE in _kinds(result)
    _fixed(result)
    assert 7 in _ids(result)[1]


def test_replaces_rest_day_place_when_no_other_day() -> None:
    candidates = [place(i) for i in (1, 2, 3, 4, 6)] + [place(5, rest_days=["MON"])]
    req = request(candidates, min_per_day=2, max_per_day=3)

    result = repair(req, _course(day(1, 1, 5)), 0)

    _fixed(result)
    assert 5 not in _ids(result)[0]
    assert len(_ids(result)[0]) == 2
    assert result.applied == [RepairKind.REPLACE_CLOSED]


# --- 4. 하루 장소 수 ------------------------------------------------------------


def test_removes_lowest_score_place_when_too_many() -> None:
    req = request([place(1), place(2), place(3), place(4)], min_per_day=2, max_per_day=3)

    result = repair(req, _course(day(1, 1, 2, 3, 4)), 0)

    _fixed(result)
    assert _ids(result) == [[1, 2, 3]]  # 후보 순서가 점수 순: 4가 가장 낮다
    assert result.applied == [RepairKind.REMOVE_EXCESS]


def test_keeps_required_place_when_too_many() -> None:
    req = request(
        [place(1), place(2), place(3), place(4, required=True)], min_per_day=2, max_per_day=3
    )

    result = repair(req, _course(day(1, 1, 2, 3, 4)), 0)

    _fixed(result)
    assert _ids(result) == [[1, 2, 4]]


def test_moves_excess_place_to_day_with_room() -> None:
    req = request([place(i) for i in range(1, 7)], min_per_day=2, max_per_day=3, days=2)

    result = repair(req, _course(day(1, 1, 2, 3, 4), day(2, 5, 6)), 0)

    _fixed(result)
    assert sorted(i for d in _ids(result) for i in d) == [1, 2, 3, 4, 5, 6]
    assert RepairKind.MOVE_EXCESS in result.applied


def test_fills_short_day_with_nearby_unused_candidate() -> None:
    req = request([place(1), place(2), place(30)], min_per_day=2, max_per_day=3)

    result = repair(req, _course(day(1, 1)), 0)

    _fixed(result)
    assert _ids(result) == [[1, 2]]  # 30보다 2가 가깝다
    assert result.applied == [RepairKind.FILL_SHORTAGE]
    added = result.course.days[0].items[1]
    assert added.stay_minutes == 90
    assert added.reason == "궁 · 동선에 맞춘 장소"


# --- 5. 영업시간 밖 -------------------------------------------------------------


def test_shortens_stay_to_fit_closing_time() -> None:
    # 10:02 도착, 90분이면 11:32에 나온다. 11:00 전에 나오려면 58분 이하.
    req = request([place(1, "10:00", "11:00"), place(2)], min_per_day=1, max_per_day=3)

    result = repair(req, _course(_items((1, 90))), 0)

    assert _kinds(result) == {ViolationKind.HOURS}
    _fixed(result)
    assert result.course.days[0].items[0].stay_minutes == 50  # 10분 단위로 덜 줄인 쪽
    assert result.applied == [RepairKind.SHORTEN_STAY]


def test_stay_is_not_shortened_below_minimum() -> None:
    req = request([place(1, "10:00", "11:00")], min_per_day=1, max_per_day=3)

    result = repair(req, _course(_items((1, 90))), 0, min_stay_minutes=60)

    assert [v.kind for v in result.violations_after] == [ViolationKind.HOURS]
    assert result.course.days[0].items[0].stay_minutes == 90


def test_shortening_never_lengthens_stay_below_minimum() -> None:
    """하한(60분)보다 이미 짧은 체류(40분)는 함께 줄일 때도 늘리지 않는다."""
    req = request([place(1), place(2), place(3)], min_per_day=1, max_per_day=3)
    original = _course(_items((1, 40), (2, 120), (3, 90)))
    repairer = repair_module._Repairer(
        req,
        CourseChecker(req),
        original,
        1,
        deadline=math.inf,
        min_stay=60,
        reason_max_chars=40,
        texts=repair_module.load_texts(),
    )
    before = [item.stay_minutes for item in original.days[0].items]

    options = list(repairer._shortenings(repairer.current.state, 0, 2))

    assert options
    for state in options:
        stays = [item.stay_minutes for item in state[0]]
        assert stays != before
        assert all(new <= old for new, old in zip(stays, before, strict=True))  # type: ignore[operator]
        assert stays[0] == 40
        assert all(stay >= 60 for stay in stays[1:])  # type: ignore[operator]


def test_reorders_places_when_too_early() -> None:
    # 1은 13시에 연다. 2(180분)를 먼저 가면 13:06에 도착한다.
    req = request([place(1, "13:00", "18:00"), place(2)], min_per_day=2, max_per_day=2)

    result = repair(req, _course(_items((1, 90), (2, 180))), 0)

    _fixed(result)
    assert _ids(result) == [[2, 1]]
    assert result.applied == [RepairKind.REORDER]


def test_replaces_place_that_never_fits_opening_hours() -> None:
    req = request(
        [place(1), place(2), place(3, "06:00", "07:00"), place(4)], min_per_day=2, max_per_day=2
    )

    result = repair(req, _course(day(1, 1, 3)), 0)

    _fixed(result)
    assert 3 not in _ids(result)[0]
    assert result.applied == [RepairKind.REPLACE_HOURS]


# --- 6. 아이 동반 20시 초과 -------------------------------------------------------


def test_kids_shortens_stay_before_20() -> None:
    req = request(
        [place(1), place(2)], kids=True, min_per_day=1, max_per_day=2, first_day_start=time(16, 0)
    )

    result = repair(req, _course(day(1, 1, 2, stay=180)), 0)

    assert _kinds(result) == {ViolationKind.KIDS_LATE}
    _fixed(result)
    assert _ids(result) == [[1, 2]]
    assert result.applied == [RepairKind.KIDS_SHORTEN]


def test_kids_removes_last_places_when_shortening_is_not_enough() -> None:
    req = request(
        [place(1), place(2), place(3)],
        kids=True,
        min_per_day=1,
        max_per_day=3,
        first_day_start=time(19, 0),
    )

    result = repair(req, _course(day(1, 1, 2, 3, stay=30)), 0)

    _fixed(result)
    assert _ids(result) == [[1]]
    assert result.applied == [RepairKind.KIDS_REMOVE_LAST]


def test_kids_never_removes_required_place() -> None:
    req = request(
        [place(1), place(2), place(3, required=True)],
        kids=True,
        min_per_day=1,
        max_per_day=3,
        first_day_start=time(19, 0),
    )

    result = repair(req, _course(day(1, 1, 2, 3, stay=30)), 0)

    _fixed(result)
    assert _ids(result) == [[3]]


# --- 날짜 모양 -----------------------------------------------------------------


def test_fixes_day_numbers_and_reuses_their_places() -> None:
    req = request([place(i) for i in range(1, 7)], min_per_day=2, max_per_day=3, days=2)

    result = repair(req, _course(day(1, 1, 2), day(1, 3, 4)), 0)

    assert _kinds(result) == {ViolationKind.DAY_NUMBERS}
    _fixed(result)
    assert [d.day_number for d in result.course.days] == [1, 2]
    assert sorted(_ids(result)[1]) == [3, 4]
    assert RepairKind.FIX_DAYS in result.applied


# --- 못 고치는 경우 ---------------------------------------------------------------


def test_returns_remaining_violations_when_candidates_run_out() -> None:
    req = request([place(1)], min_per_day=2, max_per_day=3)

    result = repair(req, _course(day(1, 1)), 0)

    assert [v.message for v in result.violations_after] == [
        "코스 1: 1일차 장소는 2~3곳이어야 합니다 (1곳)."
    ]
    assert _ids(result) == [[1]]


def test_returns_original_course_when_repair_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(self: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(repair_module._Repairer, "run", boom)
    req = request([place(1), place(2)], min_per_day=1, max_per_day=3)
    original = _course(day(1, 1, 99))

    result = repair(req, original, 0)

    assert result.course is original
    assert result.violations_after == result.violations_before


# --- 시간 상한 -----------------------------------------------------------------


def test_stops_at_time_budget_and_returns_best_so_far() -> None:
    req = request([place(1), place(2), place(3)], min_per_day=2, max_per_day=3)
    original = _course(day(1, 1, 1, 99, 2))

    result = repair(req, original, 0, budget_ms=0)

    assert result.timed_out
    assert result.applied == []
    assert result.violations_after == result.violations_before
    assert _ids(result) == [[1, 1, 99, 2]]


def test_not_timed_out_within_budget() -> None:
    req = request([place(1), place(2), place(3)], min_per_day=2, max_per_day=3)

    result = repair(req, _course(day(1, 1, 1, 99, 2)), 0, budget_ms=10_000)

    assert not result.timed_out
    assert result.violations_after == []


# --- 무작위 코스 ----------------------------------------------------------------


def _random_cases(count: int) -> list[tuple[AiCourseRequest, list[Course]]]:
    rng = random.Random(20261130)
    return [random_case(rng, n) for n in range(count)]


@pytest.mark.parametrize(("req", "courses"), _random_cases(60))
def test_random_courses(req: AiCourseRequest, courses: list[Course]) -> None:
    """위반 수가 늘지 않고, 꼭 포함 장소를 지키고, 결과가 다시 검사한 것과 같다."""
    required = {c.content_id for c in req.candidates if c.required}
    checker = CourseChecker(req)  # 코스 사이에 하루 검사 기억을 함께 쓴다
    repaired: list[Course] = []
    for index, original in enumerate(courses):
        assert checker.check(original, index + 1).violations == check_course(
            req, original, index + 1
        )
        result = repair(req, original, index, budget_ms=10_000)
        repaired.append(result.course)

        shape_broken = any(
            v.kind in (ViolationKind.DAY_NUMBERS, ViolationKind.MISSING_DAYS)
            for v in result.violations_before
        )
        if not shape_broken:
            assert len(result.violations_after) <= len(result.violations_before)
        before_ids = {i.content_id for d in original.days for i in d.items}
        after_ids = {i.content_id for d in result.course.days for i in d.items}
        assert required & before_ids <= after_ids
        assert check_course(req, result.course, index + 1) == result.violations_after
        assert checker.check(result.course, index + 1).violations == result.violations_after
        # 계약 모양 그대로 JSON 왕복된다
        assert Course.model_validate_json(result.course.model_dump_json()) == result.course

    # 한 코스용 검사와 Spring 검증 전체가 같은 문장을 낸다
    response = AiCourseResponse(courses=repaired)
    expected = [v.message for i, c in enumerate(repaired) for v in check_course(req, c, i + 1)]
    assert validate(req, response) == expected
