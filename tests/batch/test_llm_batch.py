"""Message Batches 호출 (TRD 7.1 ③). 실제 SDK에 가짜 전송 계층을 쓴다."""

import asyncio
import logging
from typing import Any

import anthropic
import pytest
from pydantic import BaseModel

from app.db.models import CallOutcome
from app.llm.batch import BatchResult, run_batch
from tests.batch.fakes import FakeBatches, errored, profile_json, succeeded


class Out(BaseModel):
    description: str


async def _run(fake: FakeBatches, users: dict[str, str], poll_sec: float = 0) -> BatchResult[Out]:
    async with fake.client() as client:
        return await run_batch(
            client,
            users,
            system="규칙",
            schema=Out,
            model="claude-sonnet-5-5",
            effort="medium",
            max_tokens=4000,
            poll_sec=poll_sec,
        )


async def test_request_params() -> None:
    fake = FakeBatches()

    await _run(fake, {"11": "원문"})

    ((request,),) = fake.batches
    assert request["custom_id"] == "11"
    params = request["params"]
    assert params["model"] == "claude-sonnet-5-5"
    assert params["max_tokens"] == 4000
    assert params["messages"] == [{"role": "user", "content": "원문"}]
    assert params["system"][0]["text"] == "규칙"
    assert params["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert params["thinking"] == {"type": "adaptive"}
    assert params["output_config"]["effort"] == "medium"
    assert params["output_config"]["format"]["type"] == "json_schema"
    # Batches는 `fallbacks`를 거부한다. Sonnet 5.5가 400을 주는 인자도 보내지 않는다.
    for key in ("fallbacks", "betas", "temperature", "tool_choice", "stream"):
        assert key not in params


async def test_results_are_matched_by_custom_id_not_order() -> None:
    # 가짜는 결과를 요청의 역순으로 돌려준다.
    fake = FakeBatches(lambda cid, params: succeeded(profile_json(description=f"장소 {cid}")))

    result = await _run(fake, {"1": "a", "2": "b", "3": "c"})

    assert {cid: item.value.description for cid, item in result.items.items() if item.value} == {
        "1": "장소 1",
        "2": "장소 2",
        "3": "장소 3",
    }


async def test_waits_until_ended() -> None:
    fake = FakeBatches(polls=3)

    result = await _run(fake, {"1": "a"})

    assert result.items["1"].outcome is CallOutcome.OK
    # 조회 3번 + 결과 주소를 얻는 조회 1번
    assert fake.retrieved["b0"] == 4
    assert result.latency_ms >= 0


async def test_failures_are_classified() -> None:
    responses: dict[str, dict[str, Any] | None] = {
        "ok": succeeded(),
        "errored": errored(),
        "expired": {"type": "expired"},
        "canceled": {"type": "canceled"},
        "schema": succeeded('{"other": 1}'),
        "refusal": succeeded("", stop_reason="refusal"),
        "cut": succeeded(stop_reason="max_tokens"),
        "missing": None,
    }
    fake = FakeBatches(lambda cid, params: responses[cid])

    result = await _run(fake, {cid: "x" for cid in responses})

    items = result.items
    assert set(items) == set(responses)
    assert {cid: item.outcome for cid, item in items.items()} == {
        "ok": CallOutcome.OK,
        "errored": CallOutcome.ERROR,
        "expired": CallOutcome.ERROR,
        "canceled": CallOutcome.ERROR,
        "schema": CallOutcome.INVALID,
        "refusal": CallOutcome.INVALID,
        "cut": CallOutcome.INVALID,
        "missing": CallOutcome.ERROR,
    }
    assert all(items[cid].value is None for cid in responses if cid != "ok")
    # 응답을 받은 호출만 토큰 수가 있다.
    answered = {cid for cid, item in items.items() if item.usage is not None}
    assert answered == {"ok", "schema", "refusal", "cut"}
    assert items["ok"].usage is not None
    assert (items["ok"].usage.input_tokens, items["ok"].usage.output_tokens) == (700, 300)
    assert items["refusal"].stop_reason == "refusal"
    assert items["errored"].error == "errored: api_error"
    assert items["expired"].error == "expired"
    assert items["canceled"].error == "canceled"


async def test_partial_success_within_one_batch() -> None:
    responses = {"1": succeeded(), "2": {"type": "expired"}, "3": succeeded()}
    fake = FakeBatches(lambda cid, params: responses[cid])

    result = await _run(fake, dict.fromkeys(responses, "x"))

    assert [cid for cid, item in sorted(result.items.items()) if item.value is not None] == [
        "1",
        "3",
    ]
    assert result.items["2"].value is None


async def test_wait_retries_transient_errors() -> None:
    fake = FakeBatches()
    fake.retrieve_errors = [500, 429, 500]

    result = await _run(fake, {"1": "a"})

    assert result.items["1"].outcome is CallOutcome.OK
    assert fake.canceled == []


async def test_wait_gives_up_and_cancels_batch() -> None:
    fake = FakeBatches()
    fake.retrieve_errors = [500] * 20

    with pytest.raises(anthropic.InternalServerError):
        await _run(fake, {"1": "a"})

    assert fake.canceled == ["b0"]
    assert fake.retrieved == {}  # 오류 응답은 정상 조회로 세지 않는다


async def test_wait_error_that_is_not_retried_cancels_batch() -> None:
    fake = FakeBatches()
    fake.retrieve_errors = [400]

    with pytest.raises(anthropic.BadRequestError):
        await _run(fake, {"1": "a"})

    assert fake.canceled == ["b0"]


async def test_cancel_failure_keeps_original_error(caplog: pytest.LogCaptureFixture) -> None:
    fake = FakeBatches()
    fake.retrieve_errors = [400]
    fake.cancel_status = 500

    with caplog.at_level(logging.WARNING), pytest.raises(anthropic.BadRequestError):
        await _run(fake, {"1": "a"})

    assert fake.canceled == ["b0"]  # 한 번만 시도한다
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "batch cancel failed"
    ]


async def test_task_cancellation_cancels_batch() -> None:
    fake = FakeBatches(polls=10**9)
    task = asyncio.create_task(_run(fake, {"1": "a"}, poll_sec=0.01))
    while not fake.retrieved:  # noqa: ASYNC110
        await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake.canceled == ["b0"]


async def test_no_cancel_after_success() -> None:
    fake = FakeBatches()

    await _run(fake, {"1": "a"})

    assert fake.canceled == []
