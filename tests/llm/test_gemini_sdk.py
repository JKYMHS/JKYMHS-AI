"""실제 `google-genai` SDK를 통과시키고 HTTP만 가짜로 바꾼다 (네트워크 없음).

SDK 버전이 바뀌어도 요청 본문(구조화 출력 설정)과 응답·오류 해석이 맞는지 확인한다.
"""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from app.db.models import CallOutcome, CallPurpose
from app.llm.call_log import MemoryCallRecorder
from app.llm.gemini import GeminiClient
from tests.llm.fakes import Course, settings

Handler = Callable[[httpx.Request], httpx.Response]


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
    def __init__(self, reply: Callable[[], httpx.Response]) -> None:
        self.reply = reply
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.reply()


async def _run(handler: Recorder, **settings_overrides: Any) -> Any:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    recorder = MemoryCallRecorder()
    client = GeminiClient(settings(**settings_overrides), recorder, http_client=http)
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
        await http.aclose()


async def test_sdk_request_and_response() -> None:
    handler = Recorder(lambda: httpx.Response(200, json=_ok_body()))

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
    handler = Recorder(lambda: httpx.Response(status, json=body))

    result = await _run(handler)

    assert result.outcome is outcome
    assert result.error == f"{status} {api_status}"
    assert len(handler.requests) == 1  # SDK 재시도도 꺼져 있다


async def test_sdk_max_tokens_is_invalid() -> None:
    body = _ok_body('{"title": "잘')
    body["candidates"][0]["finishReason"] = "MAX_TOKENS"
    handler = Recorder(lambda: httpx.Response(200, json=body))

    result = await _run(handler)

    assert result.outcome is CallOutcome.INVALID
    assert result.meta.finish_reason == "MAX_TOKENS"
    assert len(handler.requests) == 1  # 자동 이어 받기를 하지 않는다


async def test_sdk_network_timeout_is_timeout() -> None:
    def boom() -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    result = await _run(Recorder(boom))

    assert result.outcome is CallOutcome.TIMEOUT
