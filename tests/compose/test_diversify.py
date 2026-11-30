"""코스 사이 겹침 줄이기 (TRD 5.5)."""

from typing import Any

import pytest

from app.compose.diversify import diversify, overlap, place_ids
from app.compose.themes import load_themes
from app.config import Settings
from app.contract import AiCourseResponse, Course
from app.rules import validate
from tests.rules.helpers import course, day, place, request, response


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)


def courses_of(*id_lists: tuple[int, ...]) -> list[Course]:
    return response(*(course(day(1, *ids)) for ids in id_lists)).courses


def ids(c: Course) -> list[int]:
    return [item.content_id for d in c.days for item in d.items]


def one_day(candidates: list[dict[str, Any]]) -> Any:
    return request(candidates, min_per_day=1, max_per_day=3)


# ---------------------------------------------------------------------------
# 겹침 계산
# ---------------------------------------------------------------------------


def test_overlap_is_shared_over_smaller_course() -> None:
    a, b = courses_of((1, 2, 3, 4), (3, 4))[:2]
    # Jaccard면 2/4 = 0.5지만, 작은 쪽(2곳)이 모두 겹치므로 1.0
    assert overlap(a, b) == 1.0


def test_overlap_excludes_required_places() -> None:
    a, b = courses_of((1, 2, 3), (1, 4, 5))[:2]
    assert overlap(a, b) == pytest.approx(1 / 3)
    assert overlap(a, b, {1}) == 0.0


def test_overlap_of_empty_course_is_zero() -> None:
    a, b = courses_of((1,), ())[:2]
    assert overlap(a, b) == 0.0
    assert overlap(a, a, {1}) == 0.0


def test_reports_pair_overlaps_before_and_after() -> None:
    req = one_day([place(i) for i in range(1, 10)])
    result = diversify(req, courses_of((1, 2, 3), (1, 2, 3), (7, 8, 9)))

    pairs = {(p.first, p.second): (p.before, p.after) for p in result.overlaps}
    assert set(pairs) == {(1, 2), (1, 3), (2, 3)}
    assert pairs[(1, 2)][0] == 1.0
    assert pairs[(1, 2)][1] <= 0.5
    assert pairs[(1, 3)] == (0.0, 0.0)
    assert result.max_before == 1.0
    assert result.max_after <= 0.5


# ---------------------------------------------------------------------------
# 교체
# ---------------------------------------------------------------------------


def test_swaps_later_course_when_over_limit() -> None:
    req = one_day([place(i) for i in range(1, 10)])
    original = courses_of((1, 2, 3), (1, 2, 3), (7, 8, 9))

    result = diversify(req, original)

    first, second, third = result.courses
    assert ids(first) == [1, 2, 3]  # 앞 코스는 그대로
    assert ids(third) == [7, 8, 9]
    assert overlap(first, second) <= 0.5
    assert len(ids(second)) == 3
    assert len(set(ids(second))) == 3
    # 다른 코스에서 덜 쓰인 후보(4·5·6)를 먼저 쓴다
    assert set(ids(second)) - {1, 2, 3} <= {4, 5, 6}
    assert all(s.course_number == 2 and s.against == 1 for s in result.swaps)
    assert len(result.swaps) == 2
    # 위반이 늘지 않는다
    assert validate(req, AiCourseResponse(courses=result.courses)) == []


def test_within_limit_is_unchanged() -> None:
    req = one_day([place(i) for i in range(1, 10)])
    original = courses_of((1, 2, 3, 4), (1, 2, 5, 6), (7, 8, 9))
    # 1·2가 겹치지만 2/4 = 0.5로 한도 안이다

    result = diversify(req, original)

    assert result.swaps == []
    assert [ids(c) for c in result.courses] == [ids(c) for c in original]


def test_limit_is_configurable() -> None:
    req = one_day([place(i) for i in range(1, 12)])
    original = courses_of((1, 2, 3), (1, 4, 5), (7, 8, 9))

    assert diversify(req, original).swaps == []  # 1/3 ≤ 0.5
    strict = diversify(req, original, settings=settings(course_overlap_max=0.0))
    assert overlap(strict.courses[0], strict.courses[1]) == 0.0


def test_does_not_change_input_courses() -> None:
    req = one_day([place(i) for i in range(1, 10)])
    original = courses_of((1, 2, 3), (1, 2, 3), (7, 8, 9))
    snapshot = [c.model_dump() for c in original]

    diversify(req, original)

    assert [c.model_dump() for c in original] == snapshot


def test_new_place_keeps_stay_and_gets_default_reason() -> None:
    req = one_day([place(i) for i in range(1, 10)])
    original = response(
        course(day(1, 1, 2, 3)),
        course(day(1, 1, 2, 3, stay=120)),
        course(day(1, 7, 8, 9)),
    ).courses

    result = diversify(req, original)

    added = {s.added for s in result.swaps}
    new_items = [i for d in result.courses[1].days for i in d.items if i.content_id in added]
    assert new_items
    for item in new_items:
        assert item.stay_minutes == 120
        assert item.reason == "궁 · 연인에게 추천"


def test_required_places_are_never_swapped() -> None:
    req = one_day([place(1, required=True)] + [place(i) for i in range(2, 10)])
    original = courses_of((1, 2, 3), (1, 2, 3), (1, 7, 8))

    result = diversify(req, original, settings=settings(course_overlap_max=0.0))

    for c in result.courses:
        assert 1 in ids(c)
    assert all(s.removed != 1 for s in result.swaps)
    assert all(s.added != 1 for s in result.swaps)
    # 꼭 포함을 뺀 2·3은 바뀐다
    assert overlap(result.courses[0], result.courses[1], {1}) == 0.0


def test_reverts_swap_that_adds_violation() -> None:
    # 남은 후보는 모두 저녁에만 열어서, 낮에 넣으면 영업시간 위반(규칙 10)이 생긴다
    candidates = [place(i) for i in range(1, 4)] + [place(i, "20:00", "22:00") for i in range(4, 8)]
    req = one_day(candidates)
    original = courses_of((1, 2, 3), (1, 2, 3), (1, 2, 3))

    result = diversify(req, original)

    assert result.swaps == []
    assert result.reverted
    assert all(s.added in {4, 5, 6, 7} for s in result.reverted)
    assert [ids(c) for c in result.courses] == [[1, 2, 3]] * 3
    assert result.max_after == 1.0


def test_keeps_courses_when_candidates_are_short() -> None:
    req = one_day([place(i) for i in range(1, 4)])
    original = courses_of((1, 2, 3), (1, 2, 3), (1, 2, 3))

    result = diversify(req, original)

    assert result.swaps == []
    assert result.reverted == []
    assert [ids(c) for c in result.courses] == [[1, 2, 3]] * 3


def test_skips_candidates_closed_that_day() -> None:
    # MONDAY(2026-11-09)에 쉬는 후보는 고르지 않는다
    candidates = [place(i) for i in range(1, 4)] + [
        place(4, rest_days=["MON"]),
        place(5, rest_days=["MON"]),
        place(6),
    ]
    req = one_day(candidates)
    original = courses_of((1, 2, 3), (1, 2, 3), (1, 2, 3))

    result = diversify(req, original)

    added = {s.added for s in result.swaps}
    assert added == {6}
    assert 4 not in place_ids(result.courses[1]) | place_ids(result.courses[2])


def test_hidden_course_prefers_lower_ranked_candidates() -> None:
    # 후보 순서는 Spring 점수 순. 코스 3(덜 알려진)은 뒤쪽 후보를 고른다.
    req = one_day([place(i) for i in range(1, 10)])
    original = courses_of((1, 2, 3), (4, 5, 6), (1, 2, 3))

    result = diversify(req, original)

    third = result.courses[2]
    assert overlap(result.courses[0], third) <= 0.5
    added = [s.added for s in result.swaps if s.course_number == 3]
    assert added
    assert set(added) <= {7, 8, 9}
    assert 9 in added


def test_themes_follow_course_order() -> None:
    themes = load_themes()
    assert [themes.for_course(i).key for i in range(3)] == ["popular", "relaxed", "hidden"]
    extra = themes.for_course(3)
    assert extra.title == "추천 코스 4"


# ---------------------------------------------------------------------------
# 한 코스만 검사 (코스 수·일차 구성과 상관없이 되돌리기가 동작)
# ---------------------------------------------------------------------------


def test_reverts_even_when_course_count_differs_from_rules() -> None:
    # rules.courses = 3인데 코스가 2개뿐이면 응답 전체 검사는 "코스는 3개가 필요합니다."만 낸다.
    # 바뀐 코스 하나만 검사해야 영업시간 위반이 생기는 교체를 되돌릴 수 있다.
    candidates = [place(i) for i in range(1, 4)] + [place(i, "20:00", "22:00") for i in range(4, 8)]
    req = one_day(candidates)
    original = courses_of((1, 2, 3), (1, 2, 3))

    result = diversify(req, original)

    assert result.swaps == []
    assert result.reverted
    assert [ids(c) for c in result.courses] == [[1, 2, 3]] * 2


def test_swaps_when_course_count_differs_and_no_violation() -> None:
    req = one_day([place(i) for i in range(1, 10)])
    result = diversify(req, courses_of((1, 2, 3), (1, 2, 3)))

    assert result.swaps
    assert result.max_after <= 0.5


def test_course_with_wrong_day_numbers_is_not_swapped() -> None:
    # dayNumber가 틀리면 validate가 그 뒤 규칙을 검사하지 않아 위반 비교가 안 되므로 바꾸지 않는다
    req = one_day([place(i) for i in range(1, 10)])
    original = response(
        course(day(1, 1, 2, 3)),
        course(day(2, 1, 2, 3)),
        course(day(1, 7, 8, 9)),
    ).courses

    result = diversify(req, original)

    assert result.swaps == []
    assert ids(result.courses[1]) == [1, 2, 3]


# ---------------------------------------------------------------------------
# 교체 후보 고르기
# ---------------------------------------------------------------------------


def test_prefers_candidates_less_used_in_other_courses() -> None:
    # 4·5·6은 가깝고 Spring 순서도 앞이지만 코스 3에서 쓰고 있다.
    # 아무 코스에도 없는 20·21(멀고 순서도 뒤)을 먼저 고른다.
    req = one_day([place(i) for i in range(1, 7)] + [place(20), place(21)])
    original = courses_of((1, 2, 3), (1, 2, 3), (4, 5, 6))

    result = diversify(req, original)

    added = {s.added for s in result.swaps if s.course_number == 2}
    assert added == {20, 21}


def far(content_id: int) -> dict[str, Any]:
    """출발지에서 약 11km 떨어진 후보."""
    return {**place(content_id), "lat": 37.67 + content_id * 0.001}


def test_relaxed_course_picks_nearby_candidates() -> None:
    # 코스 2(이동이 짧은)는 Spring 순서가 앞인 먼 후보(10·11)보다
    # 순서가 뒤인 가까운 후보(4·5)를 고른다
    candidates = [place(1), place(2), place(3), far(10), far(11), place(4), place(5)]
    req = one_day(candidates + [place(6), place(7), place(8)])
    original = courses_of((1, 2, 3), (1, 2, 3), (6, 7, 8))

    result = diversify(req, original)

    added = {s.added for s in result.swaps if s.course_number == 2}
    assert added == {4, 5}


def test_rank_only_theme_picks_higher_ranked_far_candidates() -> None:
    # 대조군: 같은 상황에서 가까움 가중치를 0으로 둔 성격이면 먼 앞순위 후보(10·11)를 고른다.
    # 위 테스트의 결과가 가까움 점수 때문임을 확인한다.
    themes = load_themes()
    rank_only = themes.themes[0].model_copy(update={"proximity_weight": 0.0})
    popular_only = themes.model_copy(update={"themes": [rank_only] * 3})
    candidates = [place(1), place(2), place(3), far(10), far(11), place(4), place(5)]
    req = one_day(candidates + [place(6), place(7), place(8)])
    original = courses_of((1, 2, 3), (1, 2, 3), (6, 7, 8))

    result = diversify(req, original, themes=popular_only)

    added = {s.added for s in result.swaps if s.course_number == 2}
    assert added == {10, 11}
