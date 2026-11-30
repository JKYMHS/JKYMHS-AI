"""실제 Claude 호출 (키가 있을 때만).

`ANTHROPIC_API_KEY`가 있을 때만 돈다. 모델·effort·thinking은 설정값(`LLM_COMPOSE_MODEL` 등)을 쓴다.
    ANTHROPIC_API_KEY=... uv run pytest tests/llm/test_claude_live.py -s
"""

import os

import pytest
from pydantic import BaseModel

from app.config import Settings
from app.db.models import CallOutcome, CallPurpose
from app.llm.call_log import MemoryCallRecorder
from app.llm.claude import ClaudeClient

pytestmark = pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY가 없어 실제 호출을 건너뜀"
)


class Answer(BaseModel):
    city: str
    count: int


async def test_live_structured_output() -> None:
    recorder = MemoryCallRecorder()
    settings = Settings()
    client = ClaudeClient(settings, recorder)
    try:
        result = await client.generate_json(
            purpose=CallPurpose.COMPOSE,
            prompt_version="live-test",
            system="질문에 JSON으로만 답한다.",
            user="대한민국의 수도 이름과 숫자 3을 답하라.",
            schema=Answer,
            request_id=None,
            timeout_sec=settings.compose_call_timeout_sec,
            max_output_tokens=settings.compose_max_output_tokens,
        )
    finally:
        await client.aclose()

    print(result.meta)
    assert result.outcome is CallOutcome.OK, result.error
    assert result.value is not None
    assert result.value.count == 3
    assert result.meta.prompt_tokens
    assert recorder.entries[0].outcome is CallOutcome.OK
