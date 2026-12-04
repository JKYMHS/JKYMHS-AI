"""코스 구성 (TRD 5).

`ANTHROPIC_API_KEY`가 있으면 `pipeline.LlmComposer`가 코스를 짠다. 키가 없으면(로컬 개발 등)
아래 `compose`가 LLM 없이 가까운 순으로 짠다.
"""

from app.compose.nearest import load_texts, plan
from app.contract import AiCourseRequest, AiCourseResponse


async def compose(request: AiCourseRequest, *, reason_max_chars: int = 40) -> AiCourseResponse:
    """후보로 코스 `rules.courses`개를 짠다. `candidates`는 비어 있지 않아야 한다."""
    return plan(request, load_texts(), reason_max_chars=reason_max_chars)


__all__ = ["compose"]
