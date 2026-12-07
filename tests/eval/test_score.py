"""평가 채점과 집계."""

from app.compose.nearest import load_texts, plan
from app.compose.pipeline import ComposeResult
from app.contract import AiCourseRequest, AiCourseResponse
from app.db.models import CallOutcome, CallPurpose
from app.eval.builder import Case
from app.eval.score import Outcome, format_report, percentile, score_dry_run, score_result
from app.llm.call_log import CallLogEntry
from tests.rules.helpers import MONDAY, ORIGIN, place


def case(places: int = 12, *, fillable: bool = True, skips: bool = False) -> Case:
    request = AiCourseRequest.model_validate(
        {
            "requestId": 1,
            "conditions": {
                "startDate": MONDAY.isoformat(),
                "endDate": MONDAY.isoformat(),
                "startTime": "10:00",
                "companion": "couple",
                "pace": "relaxed",
                "indoor": False,
                "timeOfDay": "morning",
                "origin": ORIGIN,
            },
            "profile": {"topCategories": []},
            "candidates": [place(i) for i in range(1, places + 1)],
            "rules": {
                "courses": 3,
                "placesPerDay": {"min": 2, "max": 3},
                "lunch": "11:30-13:30",
                "dinner": "17:30-19:30",
            },
        }
    )
    return Case("서울특별시", "종로구", request, spring_skips=skips, fillable=fillable)


def result(response: AiCourseResponse, **changes: object) -> ComposeResult:
    values: dict[str, object] = {
        "response": response,
        "violations": ["a", "b"],
        "remaining": [],
        "overlap_max": 0.25,
        "reasons_replaced": 2,
        "latency_ms": 1,
    }
    return ComposeResult(**(values | changes))  # type: ignore[arg-type]


def test_valid_response_passes() -> None:
    c = case()
    outcome = score_result(c, result(plan(c.request, load_texts())), seconds=4.0)
    assert outcome.passed
    assert outcome.violations == []
    assert (outcome.before, outcome.overlap, outcome.reasons_replaced) == (2, 0.25, 2)


def test_pass_is_decided_by_validate_not_by_the_pipeline() -> None:
    c = case()
    response = plan(c.request, load_texts())
    broken = AiCourseResponse(courses=response.courses[:2])
    outcome = score_result(c, result(broken), seconds=4.0)
    assert not outcome.passed
    assert outcome.violations == ["코스는 3개가 필요합니다."]


def test_dry_run_scores_nearest_plan() -> None:
    outcome = score_dry_run(case())
    assert outcome.passed
    assert outcome.before == 0
    assert 0 <= outcome.overlap <= 1  # type: ignore[operator]
    assert outcome.reasons_replaced is None


def test_percentile_is_nearest_rank() -> None:
    values = [float(i) for i in range(1, 21)]
    assert percentile(values, 0.95) == 19.0
    assert percentile([3.0], 0.95) == 3.0


def outcomes() -> list[Outcome]:
    def make(sido: str, **changes: object) -> Outcome:
        values: dict[str, object] = {
            "sido": sido,
            "label": f"{sido} 사례",
            "fillable": True,
            "seconds": 2.0,
            "violations": [],
            "before": 1,
            "overlap": 0.2,
            "reasons_replaced": 1,
        }
        return Outcome(**(values | changes))  # type: ignore[arg-type]

    return [
        make("서울", seconds=2.0),
        make("서울", seconds=4.0, violations=["코스 1: 위반 문장"], overlap=0.6),
        make("부산", seconds=12.0, error="LLM_UNAVAILABLE", overlap=None, before=0,
             reasons_replaced=None),
        make("부산", seconds=6.0, fillable=False, violations=["코스 2: 장소 부족"]),
        make("부산", skipped=True, fillable=False, seconds=None, overlap=None, before=0,
             reasons_replaced=None),
    ]  # fmt: skip


def entry(model: str, outcome: CallOutcome = CallOutcome.OK, **tokens: int | None) -> CallLogEntry:
    return CallLogEntry(
        request_id=1,
        purpose=CallPurpose.COMPOSE,
        course_theme="popular",
        model=model,
        prompt_version="1",
        effort="medium",
        prompt_tokens=tokens.get("prompt"),
        output_tokens=tokens.get("output"),
        cache_read_tokens=tokens.get("read"),
        cache_creation_tokens=tokens.get("write"),
        stop_reason=None,
        latency_ms=1,
        outcome=outcome,
    )


def row(report: str, name: str) -> list[str]:
    line = next(line for line in report.splitlines() if line.startswith(f"| {name} |"))
    return [cell.strip() for cell in line.strip("|").split("|")]


def test_report_counts_by_region_and_total() -> None:
    report = format_report(outcomes(), [])
    # 지역, 요청, 통과, 후보 부족, 미호출, 실패, 보정 전 위반, 겹침, 이유 대체, 중앙값, p95
    assert row(report, "서울") == [
        "서울", "2", "1/2 (50%)", "0", "0", "0", "2", "0.40/0.60", "2", "3.0", "4.0",
    ]  # fmt: skip
    assert row(report, "부산") == [
        "부산", "3", "0/1 (0%)", "1", "1", "1", "1", "0.20/0.20", "1", "9.0", "12.0",
    ]  # fmt: skip
    assert row(report, "합계")[1:6] == ["5", "1/3 (33%)", "1", "1", "1"]


def test_report_shows_violations_of_responses_that_did_not_pass() -> None:
    report = format_report(outcomes(), [])
    assert "코스 1: 위반 문장" in report
    assert "코스 2: 장소 부족" in report
    assert "LLM_UNAVAILABLE" in report
    assert "후보 부족" in report


def test_report_sums_tokens_and_cost() -> None:
    entries = [
        entry("claude-sonnet-5-5", prompt=1_000_000, output=100_000, read=2_000_000, write=0),
        entry("claude-sonnet-5-5", write=1_000_000, prompt=0, output=0, read=0),
        entry("claude-sonnet-5-5", CallOutcome.TIMEOUT),
        entry("other-model", prompt=10, output=10),
    ]
    report = format_report(outcomes(), entries)
    assert "호출 4건 (OK 3, TIMEOUT 1)" in report
    assert "입력 1,000,010, 캐시 쓰기 1,000,000, 캐시 읽기 2,000,000, 출력 100,010" in report
    # 입력 $2 + 출력 $1 + 캐시 읽기 $0.2 + 캐시 쓰기 $2.5
    assert "$5.70" in report
    assert "토큰 정보가 없는 호출 1건" in report
    assert "단가를 모르는 모델의 호출 1건" in report


def test_report_without_llm_calls() -> None:
    assert "LLM 호출 없음" in format_report(outcomes(), [])
