"""실제 `google-genai` SDK를 통과시키고 HTTP 전송 계층만 가짜로 바꾼다 (네트워크 없음).

운영과 같은 경로: SDK가 직접 만드는 `httpx2` 클라이언트에 `httpx2.MockTransport`만 끼운다.

SDK 버전이 바뀌어도 요청 본문(구조화 출력 설정)과 응답·오류 해석이 맞는지 확인한다.
"""

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from app.db.models import CallOutcome, CallPurpose
from app.llm.call_log import MemoryCallRecorder
from app.llm.gemini import GeminiClient
from tests.llm.fakes import Course, settings

Handler = Callable[[httpx2.Request], httpx2.Response]


def _ok_body(text: str = '{"title": "북촌", "days": 2}') -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": text}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 11,
            "candidatesTokenCount": 5,
            "thoughtsTokenCount": 2,
            "cachedContentTokenCount": 4,
            "totalTokenCount": 18,
        },
    }


class Recorder:
    def __init__(self, reply: Callable[[], httpx2.Response]) -> None:
        self.reply = reply
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.reply()


def _sdk_async_http(client: GeminiClient) -> object:
    """SDK가 만든 비동기 HTTP 클라이언트 (비공개 속성, 백엔드 확인용)."""
    assert client._client is not None
    return client._client._api_client._async_httpx_client


def test_default_backend_is_httpx2() -> None:
    # 운영 이미지(`uv sync --no-dev`)에는 httpx가 없다. 기본 경로가 httpx2인지 확인한다.
    client = GeminiClient(settings(), MemoryCallRecorder())
    http = _sdk_async_http(client)
    assert type(http).__module__.startswith("google.genai")
    assert isinstance(http, httpx2.AsyncClient)


async def _run(handler: Recorder, **settings_overrides: Any) -> Any:
    recorder = MemoryCallRecorder()
    client = GeminiClient(
        settings(**settings_overrides), recorder, http_transport=httpx2.MockTransport(handler)
    )
    assert isinstance(_sdk_async_http(client), httpx2.AsyncClient)
    try:
        return await client.generate_json(
            purpose=CallPurpose.COMPOSE,
            prompt_version="1",
            system="시스템",
            user="사용자",
            schema=Course,
            request_id=7,
            timeout_sec=5,
            thinking_budget=0,
            max_output_tokens=128,
        )
    finally:
        await client.aclose()


async def test_sdk_request_and_response() -> None:
    handler = Recorder(lambda: httpx2.Response(200, json=_ok_body()))

    result = await _run(handler, gemini_compose_model="model-from-settings")

    assert result.outcome is CallOutcome.OK
    assert result.value == Course(title="북촌", days=2)
    assert (result.meta.prompt_tokens, result.meta.output_tokens) == (11, 5)
    assert (result.meta.thoughts_tokens, result.meta.cached_tokens) == (2, 4)

    (request,) = handler.requests
    assert request.url.path.endswith("/models/model-from-settings:generateContent")
    assert request.headers["x-goog-api-key"] == "test-key"
    body = json.loads(request.content)
    gen = body["generationConfig"]
    assert gen["responseMimeType"] == "application/json"
    assert gen["maxOutputTokens"] == 128
    assert gen["candidateCount"] == 1
    thinking = gen["thinkingConfig"]
    assert thinking.get("thinkingBudget", thinking.get("thinking_budget")) == 0
    schema = gen["responseSchema"]
    assert schema["type"] == "OBJECT"
    assert set(schema["properties"]) == {"title", "days"}
    assert set(schema["required"]) == {"title", "days"}
    assert body["systemInstruction"]["parts"][0]["text"] == "시스템"
    assert body["contents"][0]["parts"][0]["text"] == "사용자"


@pytest.mark.parametrize(
    ("status", "api_status", "outcome"),
    [
        (429, "RESOURCE_EXHAUSTED", CallOutcome.RATE_LIMITED),
        (400, "INVALID_ARGUMENT", CallOutcome.ERROR),
        (500, "INTERNAL", CallOutcome.ERROR),
        (503, "UNAVAILABLE", CallOutcome.ERROR),
    ],
)
async def test_sdk_http_errors_are_classified_without_retry(
    status: int, api_status: str, outcome: CallOutcome
) -> None:
    body = {"error": {"code": status, "message": "no", "status": api_status}}
    handler = Recorder(lambda: httpx2.Response(status, json=body))

    result = await _run(handler)

    assert result.outcome is outcome
    assert result.error == f"{status} {api_status}"
    assert len(handler.requests) == 1  # SDK 재시도도 꺼져 있다


async def test_sdk_max_tokens_is_invalid() -> None:
    body = _ok_body('{"title": "잘')
    body["candidates"][0]["finishReason"] = "MAX_TOKENS"
    handler = Recorder(lambda: httpx2.Response(200, json=body))

    result = await _run(handler)

    assert result.outcome is CallOutcome.INVALID
    assert result.meta.finish_reason == "MAX_TOKENS"
    assert len(handler.requests) == 1  # 자동 이어 받기를 하지 않는다


async def test_sdk_network_timeout_is_timeout() -> None:
    def boom() -> httpx2.Response:
        raise httpx2.ReadTimeout("slow")

    result = await _run(Recorder(boom))

    assert result.outcome is CallOutcome.TIMEOUT


@pytest.mark.parametrize(
    ("exc", "outcome"),
    [
        (httpx2.ConnectTimeout("slow"), CallOutcome.TIMEOUT),
        (httpx2.ConnectError("refused"), CallOutcome.ERROR),
        (httpx2.RemoteProtocolError("closed"), CallOutcome.ERROR),
    ],
    ids=["connect-timeout", "connect-error", "protocol-error"],
)
async def test_sdk_transport_errors(exc: Exception, outcome: CallOutcome) -> None:
    def boom() -> httpx2.Response:
        raise exc

    handler = Recorder(boom)

    result = await _run(handler)

    assert result.outcome is outcome
    assert result.error == type(exc).__name__
    assert len(handler.requests) == 1  # SDK 재시도 없음
