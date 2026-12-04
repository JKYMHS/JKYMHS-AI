"""ClaudeClient: 요청 인자, 결과 분류, 메타데이터, 동시 제한, 기록 (SDK 호출은 가짜)."""

import asyncio
import logging
from typing import Any

import httpx2
import pytest
from anthropic import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
    OverloadedError,
    RateLimitError,
)
from anthropic.types.beta import BetaMessage

from app.db.models import CallOutcome, CallPurpose
from app.llm.base import LlmClient, LlmResult
from app.llm.call_log import MemoryCallRecorder
from app.llm.claude import FALLBACK_BETA, ClaudeClient
from tests.llm.fakes import (
    Course,
    FailingRecorder,
    FakeCreate,
    HangingRecorder,
    message,
    settings,
)

SECRET_SYSTEM = "역할과-규칙-원문"
SECRET_USER = "출발지-비밀-문장"
SECRET_OUTPUT = "응답-비밀-제목"
SAMPLING_ARGS = {"temperature", "top_p", "top_k"}
OK_JSON = '{"title": "a", "days": 1}'


async def _call(client: ClaudeClient, **overrides: Any) -> LlmResult[Course]:
    kwargs: dict[str, Any] = {
        "purpose": CallPurpose.COMPOSE,
        "prompt_version": "3",
        "system": SECRET_SYSTEM,
        "user": SECRET_USER,
        "schema": Course,
        "request_id": 42,
        "course_theme": "popular",
        "timeout_sec": 5,
        "max_output_tokens": 8000,
    }
    kwargs.update(overrides)
    return await client.generate_json(**kwargs)


def _client(
    fake: FakeCreate, recorder: Any = None, **settings_overrides: Any
) -> tuple[ClaudeClient, Any]:
    recorder = recorder if recorder is not None else MemoryCallRecorder()
    return ClaudeClient(settings(**settings_overrides), recorder, create=fake), recorder


_REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def _status(cls: type[APIStatusError], code: int, kind: str) -> APIStatusError:
    body = {"type": "error", "error": {"type": kind, "message": "server said no"}}
    response = httpx2.Response(code, json=body, request=_REQUEST)
    return cls("server said no", response=response, body=body)


def test_satisfies_protocol() -> None:
    client: LlmClient = ClaudeClient(settings(), MemoryCallRecorder(), create=FakeCreate())
    assert isinstance(client, ClaudeClient)


# --- 요청 인자 -----------------------------------------------------------------


async def test_request_shape_for_compose() -> None:
    fake = FakeCreate()
    client, _ = _client(fake, llm_compose_model="compose-model-x")

    await _call(client, max_output_tokens=777)

    (call,) = fake.calls
    assert call["model"] == "compose-model-x"
    assert call["max_tokens"] == 777
    # 시스템 프롬프트(고정 부분)에 캐시 지점, 요청마다 바뀌는 내용은 user 메시지
    assert call["system"] == [
        {"type": "text", "text": SECRET_SYSTEM, "cache_control": {"type": "ephemeral"}}
    ]
    assert call["messages"] == [{"role": "user", "content": SECRET_USER}]
    # assistant prefill 없음
    assert call["messages"][-1]["role"] == "user"
    output_config = call["output_config"]
    assert output_config["effort"] == "medium"
    fmt = output_config["format"]
    assert fmt["type"] == "json_schema"
    assert set(fmt["schema"]["required"]) == {"title", "days"}
    assert fmt["schema"]["additionalProperties"] is False
    assert call["thinking"] == {"type": "between_tools"}
    assert call["timeout"] == 5
    # 거절 시 서버 쪽 대체 모델 (기본 켬)
    assert call["betas"] == [FALLBACK_BETA]
    assert call["fallbacks"] == "default"


async def test_request_never_sends_sampling_prefill_or_forced_tools() -> None:
    fake = FakeCreate()
    client, _ = _client(fake)

    await _call(client)
    await _call(client, effort="high", thinking="between_tools")

    for call in fake.calls:
        assert not SAMPLING_ARGS & set(call)
        assert "tool_choice" not in call
        assert "tools" not in call
        assert "stream" not in call
        assert [m["role"] for m in call["messages"]] == ["user"]


@pytest.mark.parametrize(
    ("overrides", "effort", "thinking"),
    [
        ({}, "medium", "between_tools"),
        ({"compose_thinking": "adaptive", "compose_effort": "low"}, "low", "adaptive"),
        ({"compose_thinking": "adaptive", "compose_effort": "xhigh"}, "xhigh", "adaptive"),
        ({"compose_thinking": "between_tools"}, "medium", "between_tools"),
        ({"compose_thinking": "between_tools", "compose_effort": "high"}, "high", "between_tools"),
    ],
)
async def test_effort_and_thinking_from_settings(
    overrides: dict[str, Any], effort: str, thinking: str
) -> None:
    fake = FakeCreate()
    client, recorder = _client(fake, **overrides)

    result = await _call(client)

    (call,) = fake.calls
    assert call["output_config"]["effort"] == effort
    # between_tools는 다른 필드를 받지 않는다 (display 등)
    assert call["thinking"] == {"type": thinking}
    assert result.meta.effort == effort
    assert result.meta.thinking == thinking
    assert recorder.entries[0].effort == effort


async def test_explicit_effort_and_thinking_override_settings() -> None:
    fake = FakeCreate()
    client, _ = _client(fake, compose_effort="medium")

    await _call(client, effort="low", thinking="between_tools")

    assert fake.calls[0]["output_config"]["effort"] == "low"
    assert fake.calls[0]["thinking"] == {"type": "between_tools"}


@pytest.mark.parametrize("effort", ["xhigh", "max"])
async def test_between_tools_rejects_high_effort(effort: str) -> None:
    fake = FakeCreate()
    client, _ = _client(fake)

    with pytest.raises(ValueError, match="between_tools"):
        await _call(client, effort=effort, thinking="between_tools")
    assert fake.calls == []


async def test_fallback_can_be_turned_off() -> None:
    fake = FakeCreate()
    client, _ = _client(fake, llm_refusal_fallback=False)

    await _call(client)

    assert "betas" not in fake.calls[0]
    assert "fallbacks" not in fake.calls[0]


async def test_profile_uses_batch_model_and_effort() -> None:
    fake = FakeCreate()
    client, _ = _client(
        fake,
        llm_batch_model="batch-model-y",
        batch_effort="low",
        compose_thinking="between_tools",
    )

    result = await _call(client, purpose=CallPurpose.PROFILE, request_id=None, course_theme=None)

    assert fake.calls[0]["model"] == "batch-model-y"
    assert fake.calls[0]["output_config"]["effort"] == "low"
    # 코스 구성의 thinking 설정은 배치에 쓰지 않는다
    assert fake.calls[0]["thinking"] == {"type": "adaptive"}
    assert result.meta.effort == "low"


async def test_embed_is_rejected() -> None:
    client, _ = _client(FakeCreate())
    with pytest.raises(ValueError, match="EMBED"):
        await _call(client, purpose=CallPurpose.EMBED)


# --- OK ---------------------------------------------------------------------


async def test_ok_returns_validated_model_and_metadata() -> None:
    client, _ = _client(FakeCreate())

    result = await _call(client)

    assert result.outcome is CallOutcome.OK
    assert result.ok
    assert result.value == Course(title="종로 한 바퀴", days=1)
    assert result.error is None
    meta = result.meta
    assert meta.model == "claude-sonnet-5-5"
    assert meta.prompt_version == "3"
    assert (meta.prompt_tokens, meta.output_tokens) == (120, 30)
    assert (meta.cache_read_tokens, meta.cache_creation_tokens) == (64, 16)
    assert meta.stop_reason == "end_turn"
    assert meta.refusal_category is None
    assert meta.fallback_used is False
    assert meta.latency_ms >= 0


async def test_ok_without_thinking_block() -> None:
    client, _ = _client(FakeCreate(message(thinking_block=False)))

    result = await _call(client)

    assert result.outcome is CallOutcome.OK


async def test_fallback_served_response_records_served_model() -> None:
    client, recorder = _client(FakeCreate(message(fallback_to="claude-sonnet-5")))

    result = await _call(client)

    assert result.outcome is CallOutcome.OK
    assert result.value == Course(title="종로 한 바퀴", days=1)
    assert result.meta.fallback_used is True
    assert result.meta.model == "claude-sonnet-5"
    assert recorder.entries[0].model == "claude-sonnet-5"


# --- INVALID ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("resp", "stop", "error_part"),
    [
        (message('{"title": "제목만"}'), "end_turn", "schema"),
        (message("not json"), "end_turn", "schema"),
        (message('{"title": 1, "days": "x"}'), "end_turn", "schema"),
        (message(""), "end_turn", "empty"),
        (message("   "), "end_turn", "empty"),
        (message(None), "end_turn", "empty"),
        (message(None, stop_reason="refusal", category="cyber"), "refusal", "refusal: cyber"),
        (message(None, stop_reason="refusal"), "refusal", "refusal: unknown"),
        (message('{"title": "잘린', stop_reason="max_tokens"), "max_tokens", "max_tokens"),
        (message(OK_JSON, stop_reason="pause_turn"), "pause_turn", "pause_turn"),
        (message(OK_JSON, stop_reason="model_context_window_exceeded"),
         "model_context_window_exceeded", "stop_reason"),
        (message(OK_JSON, stop_reason=None), None, "stop_reason"),
    ],
    ids=[
        "missing-field",
        "not-json",
        "wrong-types",
        "empty",
        "blank",
        "no-text",
        "refusal",
        "refusal-no-category",
        "max-tokens",
        "pause-turn",
        "context-window",
        "no-stop-reason",
    ],
)  # fmt: skip
async def test_invalid(resp: BetaMessage, stop: str | None, error_part: str) -> None:
    client, recorder = _client(FakeCreate(resp))

    result = await _call(client)

    assert result.outcome is CallOutcome.INVALID
    assert result.value is None
    assert not result.ok
    assert result.meta.stop_reason == stop
    assert result.error is not None
    assert error_part in result.error
    # 토큰은 실패해도 남긴다(비용 추적).
    assert result.meta.prompt_tokens == 120
    assert recorder.entries[0].outcome is CallOutcome.INVALID
    assert recorder.entries[0].stop_reason == stop


async def test_refusal_logs_category_but_not_explanation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _ = _client(FakeCreate(message(None, stop_reason="refusal", category="bio")))
    caplog.set_level(logging.INFO, logger="app.llm.claude")

    result = await _call(client)

    assert result.meta.refusal_category == "bio"
    (record,) = [r for r in caplog.records if r.getMessage() == "llm call"]
    assert record.__dict__["refusal_category"] == "bio"
    assert "거절-설명-원문" not in caplog.text + repr(vars(record))


# --- TIMEOUT / RATE_LIMITED / ERROR -----------------------------------------


async def test_timeout() -> None:
    async def slow() -> BetaMessage:
        await asyncio.sleep(5)
        return message()

    client, recorder = _client(FakeCreate(slow))

    result = await _call(client, timeout_sec=0.05)

    assert result.outcome is CallOutcome.TIMEOUT
    assert result.value is None
    assert result.meta.stop_reason is None
    assert result.meta.prompt_tokens is None
    assert 40 <= result.meta.latency_ms < 1000
    assert recorder.entries[0].outcome is CallOutcome.TIMEOUT


async def test_sdk_timeout_is_timeout() -> None:
    client, _ = _client(FakeCreate(APITimeoutError(_REQUEST)))

    result = await _call(client)

    assert result.outcome is CallOutcome.TIMEOUT
    assert result.error == "APITimeoutError"


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (_status(RateLimitError, 429, "rate_limit_error"), "429 rate_limit_error"),
        (_status(OverloadedError, 529, "overloaded_error"), "529 overloaded_error"),
    ],
    ids=["429", "529"],
)
async def test_rate_limited(exc: APIStatusError, error: str) -> None:
    fake = FakeCreate(exc)
    client, recorder = _client(fake)

    result = await _call(client)

    assert result.outcome is CallOutcome.RATE_LIMITED
    assert result.error == error
    assert len(fake.calls) == 1  # 재시도하지 않는다
    assert recorder.entries[0].outcome is CallOutcome.RATE_LIMITED


@pytest.mark.parametrize(
    "exc",
    [
        _status(BadRequestError, 400, "invalid_request_error"),
        _status(AuthenticationError, 401, "authentication_error"),
        _status(NotFoundError, 404, "not_found_error"),
        _status(InternalServerError, 500, "api_error"),
        _status(InternalServerError, 503, "api_error"),
        APIConnectionError(request=_REQUEST),
        ConnectionError("network down"),
        RuntimeError("unexpected"),
    ],
    ids=["400", "401", "404", "500", "503", "connection", "os", "runtime"],
)
async def test_error(exc: BaseException) -> None:
    fake = FakeCreate(exc)
    client, recorder = _client(fake)

    result = await _call(client)

    assert result.outcome is CallOutcome.ERROR
    assert result.value is None
    assert result.error
    assert "server said no" not in result.error  # 서버 메시지는 남기지 않는다
    assert len(fake.calls) == 1
    assert recorder.entries[0].outcome is CallOutcome.ERROR


async def test_cancellation_propagates() -> None:
    started = asyncio.Event()

    async def hang() -> BetaMessage:
        started.set()
        await asyncio.sleep(10)
        return message()

    client, _ = _client(FakeCreate(hang))
    task = asyncio.create_task(_call(client))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


# --- 키 없음 ------------------------------------------------------------------


async def test_missing_key_returns_error_without_calling(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeCreate()
    client, recorder = _client(fake, anthropic_api_key="")
    caplog.set_level(logging.WARNING, logger="app.llm.claude")

    first = await _call(client)
    second = await _call(client)

    assert fake.calls == []
    assert first.outcome is CallOutcome.ERROR
    assert second.outcome is CallOutcome.ERROR
    assert first.error == "ANTHROPIC_API_KEY not set"
    warnings = [r for r in caplog.records if "ANTHROPIC_API_KEY" in r.getMessage()]
    assert len(warnings) == 1
    assert [e.outcome for e in recorder.entries] == [CallOutcome.ERROR, CallOutcome.ERROR]


def test_missing_key_builds_no_sdk_client() -> None:
    client = ClaudeClient(settings(anthropic_api_key=""), MemoryCallRecorder())
    assert client._client is None


# --- 동시 제한 ----------------------------------------------------------------


async def test_semaphore_limits_concurrency() -> None:
    gate = asyncio.Event()

    async def wait_gate() -> BetaMessage:
        await gate.wait()
        return message()

    fake = FakeCreate(wait_gate)
    client, recorder = _client(fake, llm_concurrency=3)

    tasks = [asyncio.create_task(_call(client)) for _ in range(8)]
    for _ in range(20):
        await asyncio.sleep(0)
    assert fake.active == 3
    gate.set()
    results = await asyncio.gather(*tasks)

    assert fake.max_active == 3
    assert len(fake.calls) == 8
    assert all(r.outcome is CallOutcome.OK for r in results)
    assert len(recorder.entries) == 8


async def test_timeout_includes_semaphore_wait() -> None:
    gate = asyncio.Event()

    async def wait_gate() -> BetaMessage:
        await gate.wait()
        return message()

    fake = FakeCreate(wait_gate)
    client, _ = _client(fake, llm_concurrency=1)

    holder = asyncio.create_task(_call(client, timeout_sec=5))
    await asyncio.sleep(0.01)
    waiter = await _call(client, timeout_sec=0.05)

    assert waiter.outcome is CallOutcome.TIMEOUT
    assert len(fake.calls) == 1  # 기다리던 호출은 SDK까지 가지 않았다
    gate.set()
    assert (await holder).outcome is CallOutcome.OK


# --- 기록 ---------------------------------------------------------------------


async def test_recorder_gets_metadata_row() -> None:
    client, recorder = _client(FakeCreate(), compose_effort="low")

    result = await _call(client)

    (entry,) = recorder.entries
    assert entry.request_id == 42
    assert entry.purpose is CallPurpose.COMPOSE
    assert entry.course_theme == "popular"
    assert entry.model == "claude-sonnet-5-5"
    assert entry.prompt_version == "3"
    assert entry.effort == "low"
    assert entry.is_batch is False
    assert entry.prompt_tokens == 120
    assert entry.output_tokens == 30
    assert entry.cache_read_tokens == 64
    assert entry.cache_creation_tokens == 16
    assert entry.stop_reason == "end_turn"
    assert entry.latency_ms == result.meta.latency_ms
    assert entry.outcome is CallOutcome.OK
    assert entry.violations_json is None
    assert entry.created_at.tzinfo is None


async def test_recorder_entry_has_no_raw_text() -> None:
    resp = message(f'{{"title": "{SECRET_OUTPUT}", "days": 2}}')
    client, recorder = _client(FakeCreate(resp))

    await _call(client)

    dumped = repr(recorder.entries[0])
    assert SECRET_USER not in dumped
    assert SECRET_OUTPUT not in dumped
    assert SECRET_SYSTEM not in dumped


async def test_logs_have_no_raw_text(caplog: pytest.LogCaptureFixture) -> None:
    resp = message(f'{{"title": "{SECRET_OUTPUT}"}}')  # 스키마 불일치
    client, _ = _client(FakeCreate(resp))
    caplog.set_level(logging.DEBUG)

    result = await _call(client)

    assert result.outcome is CallOutcome.INVALID
    text = caplog.text + "".join(repr(vars(r)) for r in caplog.records)
    for secret in (SECRET_USER, SECRET_OUTPUT, SECRET_SYSTEM):
        assert secret not in text
    assert result.error is not None
    assert SECRET_OUTPUT not in result.error


@pytest.mark.parametrize("failing", [FailingRecorder(), HangingRecorder()], ids=["raises", "hangs"])
async def test_recorder_failure_keeps_result(
    failing: Any, caplog: pytest.LogCaptureFixture
) -> None:
    client = ClaudeClient(settings(), failing, create=FakeCreate(), record_timeout_sec=0.05)
    caplog.set_level(logging.WARNING, logger="app.llm.claude")

    result = await _call(client)

    assert result.outcome is CallOutcome.OK
    assert result.value == Course(title="종로 한 바퀴", days=1)
    assert any("ai_call_logs" in r.getMessage() for r in caplog.records)
