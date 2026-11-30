"""추천 이유 검사 (PRD 3.5, TRD 5.6)."""

from typing import Any

import pytest
from pydantic import ValidationError

from app.compose.reasons import (
    Cause,
    ReasonRules,
    check_text,
    load_reason_rules,
    pick_default,
    sanitize_reasons,
)
from app.compose.themes import load_themes
from app.config import Settings
from app.contract import Candidate, Course
from tests.rules.helpers import place

CANDIDATES = [
    Candidate.model_validate(place(1)),
    Candidate.model_validate({**place(2), "category": None}),
]


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)


def course_with(
    reason: str = "고궁 산책", *, title: str = "제목", summary: str = "요약", content_id: int = 1
) -> Course:
    return Course.model_validate(
        {
            "title": title,
            "summary": summary,
            "days": [
                {
                    "dayNumber": 1,
                    "items": [{"contentId": content_id, "stayMinutes": 90, "reason": reason}],
                }
            ],
        }
    )


def run(*courses: Course, **kwargs: Any) -> Any:
    return sanitize_reasons(list(courses), CANDIDATES, companion="couple", **kwargs)


def reason_of(c: Course) -> str:
    return c.days[0].items[0].reason


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("입장 무료라 부담 없는 궁", "무료"),
        ("지금 할인 중인 전시", "할인"),
        ("입장료가 저렴한 박물관", "가격"),
        ("3,000원으로 즐기는 궁궐", "원"),
        ("1만 원이면 충분한 체험", "원"),
        ("주차가 편한 공원", "주차"),
        ("예약 없이 바로 입장", "예약"),
        ("운영 시간이 긴 시장", "영업시간"),
        ("밤 10시까지 여는 시장", "시까지"),
        ("아홉시부터 문을 여는 궁", "시부터"),
        ("18:00 전에 들르기 좋은 곳", "시각"),
        ("서울 최고의 야경 명소", "최고"),
        ("야경이 최고인 전망대", "최고"),
        ("오천 원이면 충분한 체험", "원"),
        ("만 원대로 즐기는 시장", "원"),
        ("삼만원짜리 체험", "원"),
        ("공짜로 보는 전시", "공짜"),
        ("월요일 휴관인 박물관", "휴무"),
        ("명절 휴무가 없는 시장", "휴무"),
        ("서울에서 가장 큰 궁궐", "가장"),
        ("가장 아름다운 정원", "가장"),
        ("꼭 가야 할 대표 궁궐", "꼭 가야 할"),
    ],
)
def test_forbidden_expression_is_replaced(text: str, label: str) -> None:
    result = run(course_with(text))

    assert reason_of(result.courses[0]) == "궁 · 연인에게 추천"
    (fix,) = result.fixes
    assert (fix.field, fix.cause, fix.label) == ("reason", Cause.FORBIDDEN, label)
    assert (fix.course_number, fix.day_number, fix.content_id) == (1, 1, 1)


@pytest.mark.parametrize(
    "text",
    [
        "30분 거리 산책 코스",
        "2층 전시실이 넓은 박물관",
        "공원 옆 조용한 정원",
        "도시까지 이어지는 성곽길",
        "조선 시대 궁궐을 걷는 길",
        "아이와 함께 보는 체험 전시",
        "가까운 동선으로 묶은 곳",
        "1층 전시가 알찬 박물관",
        "출발지에서 가장 가까운 궁",
        "오래된 사원과 숲길",
        "종로 일원의 골목 산책",
        "학원가 옆 조용한 정원",
    ],
)
def test_normal_reason_passes(text: str) -> None:
    result = run(course_with(text))

    assert reason_of(result.courses[0]) == text
    assert result.fixes == []
    assert result.replaced == 0


def test_reason_over_limit_is_replaced() -> None:
    ok = "가" * 40
    too_long = "가" * 41

    assert run(course_with(ok)).fixes == []
    result = run(course_with(too_long))

    assert reason_of(result.courses[0]) == "궁 · 연인에게 추천"
    assert result.fixes[0].cause is Cause.TOO_LONG
    assert result.fixes[0].label is None


def test_reason_limit_is_configurable() -> None:
    result = run(course_with("가" * 11), settings=settings(reason_max_chars=10))
    assert result.fixes[0].cause is Cause.TOO_LONG
    # 기본 문장도 한도에서 자른다
    assert len(reason_of(result.courses[0])) <= 10


def test_empty_reason_is_replaced() -> None:
    result = run(course_with("  "))
    assert result.fixes[0].cause is Cause.EMPTY
    assert reason_of(result.courses[0]) == "궁 · 연인에게 추천"


def test_default_reason_without_category_or_unknown_place() -> None:
    no_category = run(course_with("무료", content_id=2))
    unknown = run(course_with("무료", content_id=999))

    assert reason_of(no_category.courses[0]) == "연인에게 추천"
    assert reason_of(unknown.courses[0]) == "연인에게 추천"


@pytest.mark.parametrize(
    ("companion", "expected"),
    [
        ("alone", "궁 · 혼자 여행하는 분에게 추천"),
        ("couple", "궁 · 연인에게 추천"),
        ("friends", "궁 · 친구에게 추천"),
        ("kids", "궁 · 아이 동반 가족에게 추천"),
        ("parents", "궁 · 부모님에게 추천"),
    ],
)
def test_default_reason_uses_companion_label(companion: Any, expected: str) -> None:
    result = sanitize_reasons([course_with("무료")], CANDIDATES, companion=companion)
    assert reason_of(result.courses[0]) == expected


def test_only_bad_reason_is_replaced() -> None:
    c = Course.model_validate(
        {
            "title": "궁궐 산책",
            "summary": "궁궐을 차례로 걷는 코스",
            "days": [
                {
                    "dayNumber": 1,
                    "items": [
                        {"contentId": 1, "stayMinutes": 90, "reason": "고궁 산책"},
                        {"contentId": 2, "stayMinutes": 60, "reason": "주차장이 넓은 곳"},
                    ],
                }
            ],
        }
    )

    result = run(c)

    (out,) = result.courses
    assert out.title == "궁궐 산책"
    assert out.summary == "궁궐을 차례로 걷는 코스"
    assert [i.reason for i in out.days[0].items] == ["고궁 산책", "연인에게 추천"]
    assert [i.stay_minutes for i in out.days[0].items] == [90, 60]
    assert result.counts() == {"forbidden": 1}


def test_title_and_summary_use_theme_defaults() -> None:
    long_title = "가" * 21
    courses = [
        course_with(title=long_title),
        course_with(summary="주차 걱정 없는 코스"),
        course_with(title="최고의 코스", summary="나" * 61),
    ]

    result = run(*courses)

    themes = load_themes()
    assert result.courses[0].title == themes.for_course(0).title
    assert result.courses[0].summary == "요약"
    assert result.courses[1].summary == themes.for_course(1).summary
    assert result.courses[2].title == themes.for_course(2).title
    assert result.courses[2].summary == themes.for_course(2).summary
    assert [(f.course_number, f.field, f.cause) for f in result.fixes] == [
        (1, "title", Cause.TOO_LONG),
        (2, "summary", Cause.FORBIDDEN),
        (3, "title", Cause.FORBIDDEN),
        (3, "summary", Cause.TOO_LONG),
    ]
    assert result.counts() == {"too_long": 2, "forbidden": 2}


def test_title_and_summary_limits_are_configurable() -> None:
    result = run(
        course_with(title="가" * 6, summary="나" * 6),
        settings=settings(title_max_chars=5, summary_max_chars=5),
    )
    assert [f.field for f in result.fixes] == ["title", "summary"]
    assert len(result.courses[0].title) <= 5
    assert len(result.courses[0].summary) <= 5


def test_does_not_change_input_courses() -> None:
    original = course_with("무료 입장", title="최고의 코스")
    snapshot = original.model_dump()

    run(original)

    assert original.model_dump() == snapshot


def test_fixes_do_not_keep_original_text() -> None:
    result = run(course_with("입장 무료"))
    assert "입장 무료" not in repr(result.fixes)


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------


def test_default_sentences_pass_their_own_check() -> None:
    rules = load_reason_rules()
    themes = load_themes()
    for index in range(4):
        theme = themes.for_course(index)
        assert check_text(theme.title, 20, rules) is None
        assert check_text(theme.summary, 60, rules) is None
    for label in rules.companion_labels.values():
        assert rules.forbidden_label(label) is None
    for companion in rules.companion_labels:
        for candidate in CANDIDATES:
            text = rules.default_reason_for(candidate, companion, 40)  # type: ignore[arg-type]
            assert check_text(text, 40, rules) is None


def test_rules_require_every_companion_label() -> None:
    data = {
        "forbidden": [],
        "defaultReason": "{category} · {companion}에게 추천",
        "defaultReasonNoCategory": "{companion}에게 추천",
        "fallbackReason": "추천 장소",
        "fallbackTitle": "추천 코스",
        "fallbackSummary": "추천 코스",
        "companionLabels": {"alone": "혼자"},
    }
    with pytest.raises(ValidationError, match="companionLabels"):
        ReasonRules.model_validate(data)


def test_rules_reject_bad_pattern() -> None:
    data = {
        "forbidden": [{"label": "x", "pattern": "("}],
        "defaultReason": "{category}",
        "defaultReasonNoCategory": "추천",
        "fallbackReason": "추천 장소",
        "fallbackTitle": "추천 코스",
        "fallbackSummary": "추천 코스",
        "companionLabels": {},
    }
    with pytest.raises(ValidationError):
        ReasonRules.model_validate(data)


def test_length_limit_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("REASON_MAX_CHARS", "SUMMARY_MAX_CHARS", "TITLE_MAX_CHARS"):
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None)
    assert (s.reason_max_chars, s.summary_max_chars, s.title_max_chars) == (40, 60, 20)

    monkeypatch.setenv("SUMMARY_MAX_CHARS", "50")
    monkeypatch.setenv("TITLE_MAX_CHARS", "15")
    s = Settings(_env_file=None)
    assert (s.summary_max_chars, s.title_max_chars) == (50, 15)


# ---------------------------------------------------------------------------
# 기본 문장도 다시 검사
# ---------------------------------------------------------------------------


def candidate_with_category(category: str) -> list[Candidate]:
    return [Candidate.model_validate({**place(1), "category": category})]


def test_default_reason_with_forbidden_category_falls_back() -> None:
    # 분류 이름에 금지 표현이 있으면 분류 없는 기본 문장을 쓴다
    result = sanitize_reasons(
        [course_with("무료")], candidate_with_category("공영주차장"), companion="couple"
    )
    assert reason_of(result.courses[0]) == "연인에게 추천"


def test_default_reason_over_limit_uses_shorter_sentence() -> None:
    # 분류가 길어 "{분류} · {동행}에게 추천"이 40자를 넘으면, 자르지 않고 더 짧은 문장을 쓴다
    result = sanitize_reasons(
        [course_with("무료")], candidate_with_category("가" * 35), companion="couple"
    )
    assert reason_of(result.courses[0]) == "연인에게 추천"


def test_default_reason_is_cut_and_rechecked_when_nothing_fits() -> None:
    # 한도가 아주 짧으면 자른 문장을 다시 검사해서 통과하는 것을 쓴다
    result = run(course_with("무료"), settings=settings(reason_max_chars=4))
    reason = reason_of(result.courses[0])
    assert 0 < len(reason) <= 4
    assert check_text(reason, 4, load_reason_rules()) is None


def test_pick_default_skips_options_that_fail_after_cut() -> None:
    rules = load_reason_rules()
    # "무료 체험 · …"은 잘라도 "무료"가 남아 걸리므로 다음 문장
    assert pick_default(["무료 체험 안내 문장", "추천 장소"], 5, rules) == "추천 장소"
    # 자르지 않고 맞는 문장이 있으면 그것을 먼저
    assert pick_default(["궁 · 연인에게 추천", "추천 장소"], 40, rules) == "궁 · 연인에게 추천"
    # 맞는 것이 없으면 자른 것 중 통과하는 첫 문장
    assert pick_default(["궁궐 산책 추천", "추천 장소"], 3, rules) == "궁궐"


def test_title_default_with_short_limit_falls_back() -> None:
    # 코스 성격 제목("인기 명소 코스", 8자)이 한도를 넘으면 더 짧은 대체 제목
    result = run(course_with(title="최고의 코스"), settings=settings(title_max_chars=5))
    assert result.courses[0].title == "추천 코스"
