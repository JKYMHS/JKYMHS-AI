"""실제 `anthropic` SDK를 통과시키고 HTTP 전송 계층만 가짜로 바꾼다 (네트워크 없음).

운영과 같은 경로: `AsyncAnthropic`에 전송 계층만 `httpx2.MockTransport`로 바꾼 HTTP 클라이언트를
넘긴다. 실제로 나가는 요청 본문·헤더와, 상태 코드별 SDK 예외의 분류를 확인한다.
"""

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest

from app.db.models import CallOutcome, CallPurpose
from app.llm.base import LlmResult
from app.llm.call_log import MemoryCallRecorder
from app.llm.claude import FALLBACK_BETA, ClaudeClient
from tests.llm.fakes import Course, message_body, settings

Reply = Callable[[httpx2.Request], httpx2.Response]


class Recorder:
    """보낸 요청을 모으고 정한 응답을 돌려주는 전송 계층 처리기."""

    def __init__(self, reply: Reply) -> None:
        self.reply = reply
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.reply(request)

    def body(self, index: int = 0) -> dict[str, Any]:
        body: dict[str, Any] = json.loads(self.requests[index].content)
        return body


def _ok(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json=message_body())


async def _run(handler: Recorder, **settings_overrides: Any) -> LlmResult[Course]:
    http = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    client = ClaudeClient(settings(**settings_overrides), MemoryCallRecorder(), http_client=http)
    try:
        return await client.generate_json(
            purpose=CallPurpose.COMPOSE,
            prompt_version="3",
            system="역할과 규칙",
            user="조건과 후보",
            schema=Course,
            request_id=1,
            timeout_sec=5,
            max_output_tokens=8000,
        )
    finally:
        await client.aclose()


def test_sdk_client_has_retries_off() -> None:
    client = ClaudeClient(settings(), MemoryCallRecorder())
    assert client._client is not None
    assert client._client.max_retries == 0


async def test_wire_request() -> None:
    handler = Recorder(_ok)

    result = await _run(handler, llm_compose_model="claude-sonnet-5-5")

    assert result.outcome is CallOutcome.OK, result.error
    assert result.value == Course(title="종로 한 바퀴", days=1)
    (request,) = handler.requests
    assert request.url.path == "/v1/messages"
    assert request.url.params.get("beta") == "true"
    assert request.headers["x-api-key"] == "test-key"
    assert FALLBACK_BETA in request.headers["anthropic-beta"].split(",")
    body = handler.body()
    assert body["model"] == "claude-sonnet-5-5"
    assert body["max_tokens"] == 8000
    assert body["fallbacks"] == "default"
    assert body["thinking"] == {"type": "between_tools"}
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"] == [{"role": "user", "content": "조건과 후보"}]
    for key in ("temperature", "top_p", "top_k", "tool_choice", "tools", "stream"):
        assert key not in body
    # 캐시 토큰이 메타데이터로
    assert (result.meta.cache_read_tokens, result.meta.cache_creation_tokens) == (64, 16)


async def test_wire_between_tools_without_fallback() -> None:
    handler = Recorder(_ok)

    result = await _run(
        handler, compose_thinking="between_tools", compose_effort="low", llm_refusal_fallback=False
    )

    assert result.outcome is CallOutcome.OK
    body = handler.body()
    assert body["thinking"] == {"type": "between_tools"}
    assert body["output_config"]["effort"] == "low"
    assert "fallbacks" not in body
    assert FALLBACK_BETA not in handler.requests[0].headers.get("anthropic-beta", "")


async def test_wire_refusal_is_invalid() -> None:
    def refusal(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, json=message_body(None, stop_reason="refusal", category="frontier_llm")
        )

    result = await _run(Recorder(refusal))

    assert result.outcome is CallOutcome.INVALID
    assert result.meta.refusal_category == "frontier_llm"


@pytest.mark.parametrize(
    ("status", "kind", "outcome"),
    [
        (429, "rate_limit_error", CallOutcome.RATE_LIMITED),
        (529, "overloaded_error", CallOutcome.RATE_LIMITED),
        (400, "invalid_request_error", CallOutcome.ERROR),
        (401, "authentication_error", CallOutcome.ERROR),
        (500, "api_error", CallOutcome.ERROR),
        (503, "api_error", CallOutcome.ERROR),
    ],
)
async def test_status_codes(status: int, kind: str, outcome: CallOutcome) -> None:
    body = {"type": "error", "error": {"type": kind, "message": "server said no"}}
    handler = Recorder(lambda request: httpx2.Response(status, json=body))

    result = await _run(handler)

    assert result.outcome is outcome
    assert result.error == f"{status} {kind}"
    assert len(handler.requests) == 1  # SDK 재시도도 끔


async def test_transport_timeout_is_timeout() -> None:
    def slow(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    handler = Recorder(slow)

    result = await _run(handler)

    assert result.outcome is CallOutcome.TIMEOUT
    assert result.error == "APITimeoutError"
    assert len(handler.requests) == 1


@pytest.mark.parametrize(
    "exc",
    [httpx2.ConnectError("refused"), httpx2.RemoteProtocolError("closed")],
    ids=["connect", "protocol"],
)
async def test_transport_errors_are_error(exc: Exception) -> None:
    def boom(request: httpx2.Request) -> httpx2.Response:
        raise exc

    handler = Recorder(boom)

    result = await _run(handler)

    assert result.outcome is CallOutcome.ERROR
    assert result.error == "APIConnectionError"
    assert len(handler.requests) == 1
