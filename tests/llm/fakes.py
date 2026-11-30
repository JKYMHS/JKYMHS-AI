"""Gemini SDK 가짜와 응답 생성 도우미."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from google.genai import types
from pydantic import BaseModel

from app.config import Settings
from app.llm.call_log import CallLogEntry


class Course(BaseModel):
    title: str
    days: int


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"gemini_api_key": "test-key"}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def response(
    text: str | None = '{"title": "종로 한 바퀴", "days": 1}',
    *,
    finish: types.FinishReason | None = types.FinishReason.STOP,
    block: types.BlockedReason | None = None,
    usage: bool = True,
) -> types.GenerateContentResponse:
    candidates = None
    if text is not None or finish is not None:
        parts = [types.Part(text=text)] if text is not None else None
        candidates = [
            types.Candidate(
                content=types.Content(role="model", parts=parts),
                finish_reason=finish,
            )
        ]
    return types.GenerateContentResponse(
        candidates=None if block is not None else candidates,
        prompt_feedback=(
            types.GenerateContentResponsePromptFeedback(block_reason=block)
            if block is not None
            else None
        ),
        usage_metadata=(
            types.GenerateContentResponseUsageMetadata(
                prompt_token_count=120,
                candidates_token_count=30,
                thoughts_token_count=7,
                cached_content_token_count=64,
                total_token_count=157,
            )
            if usage
            else None
        ),
    )


Behavior = Callable[[], Awaitable[types.GenerateContentResponse]]


class FakeGenerate:
    """`client.aio.models.generate_content` 대신. 받은 인자를 모으고 정한 동작을 한다."""

    def __init__(
        self,
        result: types.GenerateContentResponse | BaseException | Behavior | None = None,
    ) -> None:
        self.result = response() if result is None else result
        self.calls: list[dict[str, Any]] = []
        self.active = 0
        self.max_active = 0

    async def __call__(
        self, *, model: str, contents: str, config: types.GenerateContentConfig
    ) -> types.GenerateContentResponse:
        self.calls.append({"model": model, "contents": contents, "config": config})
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
