"""평가 실행: 가짜 LLM으로 실제 파이프라인을 돌린다. Claude는 부르지 않는다."""

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from pydantic import BaseModel

from app.compose.nearest import load_texts, plan
from app.compose.pipeline import LlmComposer
from app.config import Settings
from app.contract import AiCourseRequest
from app.db.models import CallOutcome
from app.eval.builder import Case, generate_cases
from app.eval.courses import _run, evaluate, main
from app.llm import CallMeta, LlmResult, Prompt
from tests.eval.test_builder import REGIONS, world


class SlowFake:
    """요청마다 임시 구성의 코스를 돌려주고, 동시에 처리 중인 요청 수를 센다."""

    def __init__(self, cases: list[Case], failing: set[int] | None = None) -> None:
        self.requests: dict[int, AiCourseRequest] = {c.request.request_id: c.request for c in cases}
        self.failing = failing or set()
        self.active: dict[int, int] = {}
        self.most = 0

    async def generate_json[T: BaseModel](self, **kwargs: Any) -> LlmResult[T]:
        number = kwargs["request_id"]
        self.active[number] = self.active.get(number, 0) + 1
        self.most = max(self.most, len(self.active))
        await asyncio.sleep(0.01)
        self.active[number] -= 1
        if not self.active[number]:
            del self.active[number]
        meta = CallMeta("m", "1", None, None, 1)
        if number in self.failing:
            return LlmResult(CallOutcome.ERROR, meta, error="500")
        courses = plan(self.requests[number], load_texts()).courses
        index = ["popular", "relaxed", "hidden"].index(kwargs["course_theme"])
        return LlmResult(CallOutcome.OK, meta, value=courses[index])  # type: ignore[arg-type]

    async def aclose(self) -> None:
        return None


def composer(llm: SlowFake) -> LlmComposer:
    return LlmComposer(Settings(_env_file=None), llm, Prompt("compose", "1", "규칙"))


async def test_composes_two_requests_at_a_time() -> None:
    cases = generate_cases(world(), REGIONS, count=12, seed=1)
    called = [c.request.request_id for c in cases if not c.spring_skips]
    llm = SlowFake(cases, failing={called[0]})
    outcomes = await evaluate(cases, composer(llm))
    assert llm.most == 2
    assert [o.label.split()[0] for o in outcomes] == [f"#{n}" for n in range(1, 13)]
    assert outcomes[called[0] - 1].error == "LLM_UNAVAILABLE"
    assert all(o.error is None and o.seconds is not None for o in outcomes if _ran(o, called[1:]))


def _ran(outcome: Any, numbers: list[int]) -> bool:
    return int(outcome.label.split()[0][1:]) in numbers


async def test_requests_spring_would_not_send_are_not_composed() -> None:
    cases = generate_cases(world(), REGIONS, count=3, seed=1)
    skipped = [replace(case, spring_skips=True) for case in cases]
    llm = SlowFake(cases)
    outcomes = await evaluate(skipped, composer(llm))
    assert llm.most == 0
    assert all(o.skipped for o in outcomes)


async def test_unexpected_error_fails_only_that_request() -> None:
    cases = [
        replace(c, spring_skips=False) for c in generate_cases(world(), REGIONS, count=2, seed=1)
    ]
    llm = SlowFake(cases[1:])  # 첫 요청은 가짜가 모르므로 KeyError
    outcomes = await evaluate(cases, composer(llm))
    assert [o.error for o in outcomes] == ["KeyError", None]


async def test_dry_run_does_not_need_a_composer() -> None:
    cases = generate_cases(world(), REGIONS, count=4, seed=1)
    outcomes = await evaluate(cases, None)
    assert [o.seconds for o in outcomes] == [None] * 4


@pytest.mark.parametrize(
    ("env", "argv", "message"),
    [
        ({"AI_DB_USER": ""}, ["--dry-run"], "AI_DB_USER"),
        ({"AI_DB_USER": "u", "ANTHROPIC_API_KEY": ""}, [], "ANTHROPIC_API_KEY"),
        ({"AI_DB_USER": "u"}, ["--requests", "0", "--dry-run"], "--requests"),
    ],
)
def test_stops_before_connecting(
    env: dict[str, str],
    argv: list[str],
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(
        _env_file=None,
        ai_db_user=env.get("AI_DB_USER", ""),
        anthropic_api_key=env.get("ANTHROPIC_API_KEY", ""),
    )
    monkeypatch.setattr("app.eval.courses.get_settings", lambda: settings)
    with pytest.raises(SystemExit) as stop:
        main(argv)
    assert message in str(stop.value) + capsys.readouterr().err


def _stub_run(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def run(_: Settings, **kwargs: Any) -> None:
        calls.append(kwargs)

    settings = Settings(_env_file=None, ai_db_user="u", anthropic_api_key="k")
    monkeypatch.setattr("app.eval.courses.get_settings", lambda: settings)
    monkeypatch.setattr("app.eval.courses._run", run)
    return calls


def test_announces_the_claude_calls_before_a_real_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _stub_run(monkeypatch)
    main(["--requests", "20"])
    assert "요청 20건, Claude 호출 약 60번 이상" in capsys.readouterr().out
    assert calls == [{"count": 20, "seed": 1, "dry_run": False}]


def test_more_than_20_requests_need_yes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _stub_run(monkeypatch)
    with pytest.raises(SystemExit) as stop:
        main(["--requests", "21"])
    assert "--yes" in str(stop.value)
    assert calls == []
    main(["--requests", "21", "--yes"])
    assert "요청 21건, Claude 호출 약 63번 이상" in capsys.readouterr().out
    assert len(calls) == 1


def test_dry_run_needs_no_yes_and_calls_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _stub_run(monkeypatch)
    main(["--requests", "500", "--dry-run"])
    assert "Claude 호출" not in capsys.readouterr().out
    assert calls[0]["dry_run"] is True


async def test_unreadable_jkymhs_is_a_short_message(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(_: Settings) -> Any:
        raise ConnectionRefusedError("host=10.1.2.3 user=ai_server")

    monkeypatch.setattr("app.eval.courses.load", refuse)
    with pytest.raises(SystemExit) as stop:
        await _run(Settings(_env_file=None, ai_db_user="u"), count=1, seed=1, dry_run=True)
    message = str(stop.value)
    assert stop.value.code == message
    assert "jkymhs 콘텐츠 테이블을 읽지 못했습니다" in message
    assert "DB.md 6" in message
    assert "ConnectionRefusedError" in message
    assert "10.1.2.3" not in message
    assert "ai_server" not in message
