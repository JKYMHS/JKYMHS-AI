"""LLM 호출 결과와 클라이언트 프로토콜 (TRD 5.3).

호출하는 쪽(코스 구성, 보강 배치)은 이 모듈의 `LlmClient`·`LlmResult`만 본다.
어느 LLM을 쓰는지는 구현(`app.llm.claude.ClaudeClient`)이 정한다.
"""

from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel

from app.config import Effort, ThinkingMode
from app.db.models import CallOutcome, CallPurpose


@dataclass(frozen=True, slots=True)
class CallMeta:
    """호출 메타데이터. `ai_call_logs`의 열과 로그 필드에 쓴다. 원문은 담지 않는다."""

    # 응답을 만든 모델. 거절 뒤 다른 모델이 이어 받았으면 그 모델이다.
    model: str
    prompt_version: str
    effort: Effort | None
    thinking: ThinkingMode | None
    latency_ms: int
    # 캐시되지 않은 입력 토큰 (`usage.input_tokens`)
    prompt_tokens: int | None = None
    # thinking 토큰을 포함한 출력 토큰
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    stop_reason: str | None = None
    # `stop_reason`이 `refusal`일 때의 `stop_details.category` (예: "cyber"). 없으면 None.
    refusal_category: str | None = None
    # 거절 뒤 서버가 다른 모델로 다시 시도해 그 모델이 응답했는지
    fallback_used: bool = False


@dataclass(frozen=True, slots=True)
class LlmResult[T: BaseModel]:
    outcome: CallOutcome
    meta: CallMeta
    value: T | None = None
    # 실패 사유 요약 (예: "429 rate_limit_error", "schema: 2 errors"). 원문은 담지 않는다.
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome is CallOutcome.OK and self.value is not None


class LlmClient(Protocol):
    """구조화 출력 호출 한 번. 실패해도 예외 대신 `LlmResult`를 돌려준다.

    `effort`·`thinking`을 주지 않으면 용도별 설정값을 쓴다.
    """

    async def generate_json[T: BaseModel](
        self,
        *,
        purpose: CallPurpose,
        prompt_version: str,
        system: str,
        user: str,
        schema: type[T],
        request_id: int | None,
        course_theme: str | None = None,
        timeout_sec: float,
        max_output_tokens: int,
        effort: Effort | None = None,
        thinking: ThinkingMode | None = None,
    ) -> LlmResult[T]: ...

    async def aclose(self) -> None: ...
