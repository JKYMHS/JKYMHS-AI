"""실제 Gemini 호출 (키가 있을 때만).

`GEMINI_API_KEY`가 있을 때만 돈다. 모델은 `GEMINI_COMPOSE_MODEL`(설정값)을 쓴다.
    GEMINI_API_KEY=... uv run pytest tests/llm/test_gemini_live.py -s
"""

import os

import pytest
from pydantic import BaseModel

from app.config import Settings
from app.db.models import CallOutcome, CallPurpose
from app.llm.call_log import MemoryCallRecorder
from app.llm.gemini import GeminiClient

pytestmark = pytest.mark.skipif(
    not os.environ.get("GEMINI_API_KEY"), reason="GEMINI_API_KEY가 없어 실제 호출을 건너뜀"
)


class Answer(BaseModel):
    city: str
    count: int


async def test_live_structured_output() -> None:
    recorder = MemoryCallRecorder()
    client = GeminiClient(Settings(), recorder)
    try:
        result = await client.generate_json(
            purpose=CallPurpose.COMPOSE,
            prompt_version="live-test",
            system="JSON으로만 답한다.",
            user="대한민국의 수도 이름과 숫자 3을 답하라.",
            schema=Answer,
            request_id=None,
            timeout_sec=20,
            thinking_budget=0,
            max_output_tokens=64,
        )
    finally:
        await client.aclose()

    print(result.meta)
    assert result.outcome is CallOutcome.OK, result.error
    assert result.value is not None
    assert result.value.count == 3
    assert result.meta.prompt_tokens
    assert recorder.entries[0].outcome is CallOutcome.OK
