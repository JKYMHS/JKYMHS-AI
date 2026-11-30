"""Claude SDK 가짜와 응답 생성 도우미."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from anthropic.types.beta import BetaMessage
from pydantic import BaseModel

from app.config import Settings
from app.llm.call_log import CallLogEntry

OK_TEXT = '{"title": "종로 한 바퀴", "days": 1}'


class Course(BaseModel):
    title: str
    days: int


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"anthropic_api_key": "test-key"}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def message_body(
    text: str | None = OK_TEXT,
    *,
    stop_reason: str | None = "end_turn",
    model: str = "claude-sonnet-5-5",
    category: str | None = None,
    thinking_block: bool = True,
    fallback_to: str | None = None,
) -> dict[str, Any]:
    """Messages API 응답 본문(JSON). 숫자는 확인하기 쉬운 값으로 고정한다."""
    content: list[dict[str, Any]] = []
    if thinking_block:
        # display 기본값(omitted)이면 thinking 텍스트는 빈 문자열로 온다.
        content.append({"type": "thinking", "thinking": "", "signature": "sig"})
    if fallback_to is not None:
        content.append(
            {
                "type": "fallback",
                "from": {"model": model},
                "to": {"model": fallback_to},
                "trigger": {"type": "refusal", "category": "cyber"},
            }
        )
    if text is not None:
        content.append({"type": "text", "text": text})
    usage: dict[str, Any] = {
        "input_tokens": 120,
        "output_tokens": 30,
        "cache_read_input_tokens": 64,
        "cache_creation_input_tokens": 16,
    }
    if fallback_to is not None:
        tokens = {"cache_read_input_tokens": 64, "cache_creation_input_tokens": 16}
        usage["iterations"] = [
            {"type": "message", "model": model, "input_tokens": 120, "output_tokens": 0} | tokens,
            {"type": "fallback_message", "model": fallback_to, "input_tokens": 120}
            | {"output_tokens": 30}
            | tokens,
        ]
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": fallback_to or model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "stop_details": (
            {"type": "refusal", "category": category, "explanation": "거절-설명-원문"}
            if stop_reason == "refusal"
            else None
        ),
        "usage": usage,
    }


def message(text: str | None = OK_TEXT, **kwargs: Any) -> BetaMessage:
    return BetaMessage.model_validate(message_body(text, **kwargs))


Behavior = Callable[[], Awaitable[BetaMessage]]


class FakeCreate:
    """`client.beta.messages.create` 대신. 받은 인자를 모으고 정한 동작을 한다."""

    def __init__(self, result: BetaMessage | BaseException | Behavior | None = None) -> None:
        self.result = message() if result is None else result
        self.calls: list[dict[str, Any]] = []
        self.active = 0
        self.max_active = 0

    async def __call__(self, **kwargs: Any) -> BetaMessage:
        self.calls.append(kwargs)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0)
            if isinstance(self.result, BaseException):
                raise self.result
            if callable(self.result):
                return await self.result()
            return self.result
        finally:
            self.active -= 1


class FailingRecorder:
    def __init__(self, exc: BaseException | None = None) -> None:
        self.exc = exc or RuntimeError("db down")
        self.calls = 0

    async def record(self, entry: CallLogEntry) -> None:
        self.calls += 1
        raise self.exc


class HangingRecorder:
    async def record(self, entry: CallLogEntry) -> None:
        await asyncio.sleep(10)
