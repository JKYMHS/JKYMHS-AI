"""GeminiClient: 결과 분류, 메타데이터, 동시 제한, 기록 (SDK는 가짜)."""

import asyncio
import logging
from typing import Any

import httpx2
import pytest
from google.genai import errors, types

from app.db.models import CallOutcome, CallPurpose
from app.llm.call_log import MemoryCallRecorder
from app.llm.gemini import GeminiClient, LlmResult
from tests.llm.fakes import (
    Course,
    FailingRecorder,
    FakeGenerate,
    HangingRecorder,
    response,
    settings,
)

SECRET_USER = "출발지-비밀-문장"
SECRET_OUTPUT = "응답-비밀-제목"


async def _call(client: GeminiClient, **overrides: Any) -> LlmResult[Course]:
    kwargs: dict[str, Any] = {
        "purpose": CallPurpose.COMPOSE,
        "prompt_version": "3",
        "system": "역할과 규칙",
        "user": SECRET_USER,
        "schema": Course,
        "request_id": 42,
        "course_theme": "popular",
        "timeout_sec": 5,
        "thinking_budget": 0,
        "max_output_tokens": 256,
    }
    kwargs.update(overrides)
    return await client.generate_json(**kwargs)


def _client(
    fake: FakeGenerate, recorder: Any = None, **settings_overrides: Any
) -> tuple[GeminiClient, Any]:
    recorder = recorder if recorder is not None else MemoryCallRecorder()
    return GeminiClient(settings(**settings_overrides), recorder, generate=fake), recorder


# --- OK ---------------------------------------------------------------------


async def test_ok_returns_validated_model_and_metadata() -> None:
    fake = FakeGenerate()
    client, recorder = _client(fake, gemini_compose_model="compose-model-x")

    result = await _call(client)

    assert result.outcome is CallOutcome.OK
    assert result.ok
    assert result.value == Course(title="종로 한 바퀴", days=1)
    assert result.error is None
    meta = result.meta
    assert meta.model == "compose-model-x"
    assert meta.prompt_version == "3"
    assert meta.thinking_budget == 0
    assert (meta.prompt_tokens, meta.output_tokens) == (120, 30)
    assert (meta.thoughts_tokens, meta.cached_tokens) == (7, 64)
    assert meta.finish_reason == "STOP"
    assert meta.latency_ms >= 0


async def test_request_uses_structured_output_config() -> None:
    fake = FakeGenerate()
    client, _ = _client(fake, gemini_compose_model="compose-model-x")

    await _call(client, thinking_budget=512, max_output_tokens=777)

    (call,) = fake.calls
    assert call["model"] == "compose-model-x"
    assert call["contents"] == SECRET_USER
    config: types.GenerateContentConfig = call["config"]
    assert config.system_instruction == "역할과 규칙"
    assert config.response_mime_type == "application/json"
    assert config.response_schema is Course
    assert config.max_output_tokens == 777
    assert config.thinking_config is not None
    assert config.thinking_config.thinking_budget == 512
    assert config.candidate_count == 1
    assert config.automatic_continuation is False


async def test_thinking_budget_none_leaves_model_default() -> None:
    fake = FakeGenerate()
    client, recorder = _client(fake)

    result = await _call(client, thinking_budget=None)

    assert fake.calls[0]["config"].thinking_config is None
    assert result.meta.thinking_budget is None
    assert recorder.entries[0].thinking_budget is None


async def test_profile_uses_batch_model_and_embed_is_rejected() -> None:
    fake = FakeGenerate()
    client, _ = _client(fake, gemini_batch_model="batch-model-y")

    result = await _call(client, purpose=CallPurpose.PROFILE, request_id=None, course_theme=None)

    assert result.meta.model == "batch-model-y"
    with pytest.raises(ValueError, match="EMBED"):
        await _call(client, purpose=CallPurpose.EMBED)


# --- INVALID ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("resp", "finish", "error_part"),
    [
        (response('{"title": "제목만"}'), "STOP", "schema"),
        (response("not json"), "STOP", "schema"),
        (response('{"title": 1, "days": "x"}'), "STOP", "schema"),
        (response(""), "STOP", "empty"),
        (response("   "), "STOP", "empty"),
        (response(None), "STOP", "empty"),
        (response(None, finish=types.FinishReason.SAFETY), "SAFETY", "finish_reason"),
        (
            response('{"title": "잘린', finish=types.FinishReason.MAX_TOKENS),
            "MAX_TOKENS",
            "finish_reason",
        ),
        (response(finish=types.FinishReason.RECITATION), "RECITATION", "finish_reason"),
        (response(finish=None), None, "finish_reason"),
        (response(block=types.BlockedReason.SAFETY), "BLOCKED_SAFETY", "blocked"),
    ],
    ids=[
        "missing-field",
        "not-json",
        "wrong-types",
        "empty",
        "blank",
        "no-text",
        "safety",
        "max-tokens",
        "recitation",
        "no-finish-reason",
        "prompt-blocked",
    ],
)
async def test_invalid(
    resp: types.GenerateContentResponse, finish: str | None, error_part: str
) -> None:
    client, recorder = _client(FakeGenerate(resp))

    result = await _call(client)

    assert result.outcome is CallOutcome.INVALID
    assert result.value is None
    assert not result.ok
    assert result.meta.finish_reason == finish
    assert result.error is not None
    assert error_part in result.error
    # 토큰은 실패해도 남긴다(비용 추적).
    assert result.meta.prompt_tokens == 120
    assert recorder.entries[0].outcome is CallOutcome.INVALID
    assert recorder.entries[0].finish_reason == finish


async def test_missing_usage_metadata_gives_null_tokens() -> None:
    client, recorder = _client(FakeGenerate(response(usage=False)))

    result = await _call(client)

    assert result.outcome is CallOutcome.OK
    entry = recorder.entries[0]
    assert (entry.prompt_tokens, entry.output_tokens) == (None, None)
    assert (entry.thoughts_tokens, entry.cached_tokens) == (None, None)


# --- TIMEOUT / RATE_LIMITED / ERROR -----------------------------------------


async def test_timeout() -> None:
    async def slow() -> types.GenerateContentResponse:
        await asyncio.sleep(5)
        return response()

    client, recorder = _client(FakeGenerate(slow))

    result = await _call(client, timeout_sec=0.05)

    assert result.outcome is CallOutcome.TIMEOUT
    assert result.value is None
    assert result.meta.finish_reason is None
    assert result.meta.prompt_tokens is None
    assert 40 <= result.meta.latency_ms < 1000
    assert recorder.entries[0].outcome is CallOutcome.TIMEOUT


@pytest.mark.parametrize(
    "exc",
    [httpx2.ReadTimeout("slow"), httpx2.ConnectTimeout("slow"), httpx2.PoolTimeout("busy")],
    ids=["read", "connect", "pool"],
)
async def test_httpx2_timeout_is_timeout(exc: BaseException) -> None:
    client, _ = _client(FakeGenerate(exc))

    result = await _call(client)

    assert result.outcome is CallOutcome.TIMEOUT
    assert result.error == type(exc).__name__


def _api_error(code: int, status: str) -> errors.APIError:
    body = {"error": {"code": code, "message": "server said no", "status": status}}
    if code >= 500:
        return errors.ServerError(code, body)
    return errors.ClientError(code, body)


async def test_rate_limited_on_429() -> None:
    client, recorder = _client(FakeGenerate(_api_error(429, "RESOURCE_EXHAUSTED")))

    result = await _call(client)

    assert result.outcome is CallOutcome.RATE_LIMITED
    assert result.error == "429 RESOURCE_EXHAUSTED"
    assert recorder.entries[0].outcome is CallOutcome.RATE_LIMITED


@pytest.mark.parametrize(
    "exc",
    [
        _api_error(400, "INVALID_ARGUMENT"),
        _api_error(403, "PERMISSION_DENIED"),
        _api_error(404, "NOT_FOUND"),
        _api_error(500, "INTERNAL"),
        _api_error(503, "UNAVAILABLE"),
        httpx2.ConnectError("refused"),
        httpx2.RemoteProtocolError("closed"),
        ConnectionError("network down"),
        RuntimeError("unexpected"),
    ],
    ids=["400", "403", "404", "500", "503", "connect", "protocol", "os", "runtime"],
)
async def test_error(exc: BaseException) -> None:
    fake = FakeGenerate(exc)
    client, recorder = _client(fake)

    result = await _call(client)

    assert result.outcome is CallOutcome.ERROR
    assert result.value is None
    assert result.error
    assert len(fake.calls) == 1  # 재시도하지 않는다
    assert recorder.entries[0].outcome is CallOutcome.ERROR


async def test_cancellation_propagates() -> None:
    started = asyncio.Event()

    async def hang() -> types.GenerateContentResponse:
        started.set()
        await asyncio.sleep(10)
        return response()

    client, recorder = _client(FakeGenerate(hang))
    task = asyncio.create_task(_call(client))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


# --- 키 없음 ------------------------------------------------------------------


async def test_missing_key_returns_error_without_calling(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeGenerate()
    client, recorder = _client(fake, gemini_api_key="")
    caplog.set_level(logging.WARNING, logger="app.llm.gemini")

    first = await _call(client)
    second = await _call(client)

    assert fake.calls == []
    assert first.outcome is CallOutcome.ERROR
    assert second.outcome is CallOutcome.ERROR
    assert first.error == "GEMINI_API_KEY not set"
    warnings = [r for r in caplog.records if "GEMINI_API_KEY" in r.getMessage()]
    assert len(warnings) == 1
    assert [e.outcome for e in recorder.entries] == [CallOutcome.ERROR, CallOutcome.ERROR]


def test_missing_key_builds_no_sdk_client() -> None:
    client = GeminiClient(settings(gemini_api_key=""), MemoryCallRecorder())
    assert client._client is None


# --- 동시 제한 ----------------------------------------------------------------


async def test_semaphore_limits_concurrency() -> None:
    gate = asyncio.Event()

    async def wait_gate() -> types.GenerateContentResponse:
        await gate.wait()
        return response()

    fake = FakeGenerate(wait_gate)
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

    async def wait_gate() -> types.GenerateContentResponse:
        await gate.wait()
        return response()

    fake = FakeGenerate(wait_gate)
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
    client, recorder = _client(FakeGenerate(), gemini_compose_model="compose-model-x")

    result = await _call(client)

    (entry,) = recorder.entries
    assert entry.request_id == 42
    assert entry.purpose is CallPurpose.COMPOSE
    assert entry.course_theme == "popular"
    assert entry.model == "compose-model-x"
    assert entry.prompt_version == "3"
    assert entry.thinking_budget == 0
    assert entry.is_batch is False
    assert entry.prompt_tokens == 120
    assert entry.output_tokens == 30
    assert entry.thoughts_tokens == 7
    assert entry.cached_tokens == 64
    assert entry.finish_reason == "STOP"
    assert entry.latency_ms == result.meta.latency_ms
    assert entry.outcome is CallOutcome.OK
    assert entry.violations_json is None
    assert entry.created_at.tzinfo is None


async def test_recorder_entry_has_no_raw_text() -> None:
    resp = response(f'{{"title": "{SECRET_OUTPUT}", "days": 2}}')
    client, recorder = _client(FakeGenerate(resp))

    await _call(client)

    dumped = repr(recorder.entries[0])
    assert SECRET_USER not in dumped
    assert SECRET_OUTPUT not in dumped
    assert "역할과 규칙" not in dumped


async def test_logs_have_no_raw_text(caplog: pytest.LogCaptureFixture) -> None:
    resp = response(f'{{"title": "{SECRET_OUTPUT}"}}')  # 스키마 불일치
    client, _ = _client(FakeGenerate(resp))
    caplog.set_level(logging.DEBUG)

    result = await _call(client)

    assert result.outcome is CallOutcome.INVALID
    text = caplog.text + "".join(repr(vars(r)) for r in caplog.records)
    assert SECRET_USER not in text
    assert SECRET_OUTPUT not in text
    assert result.error is not None
    assert SECRET_OUTPUT not in result.error


@pytest.mark.parametrize("failing", [FailingRecorder(), HangingRecorder()], ids=["raises", "hangs"])
async def test_recorder_failure_keeps_result(
    failing: Any, caplog: pytest.LogCaptureFixture
) -> None:
    client = GeminiClient(settings(), failing, generate=FakeGenerate(), record_timeout_sec=0.05)
    caplog.set_level(logging.WARNING, logger="app.llm.gemini")

    result = await _call(client)

    assert result.outcome is CallOutcome.OK
    assert result.value == Course(title="종로 한 바퀴", days=1)
    assert any("ai_call_logs" in r.getMessage() for r in caplog.records)
