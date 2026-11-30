"""LLM 호출 기록 (`ai.ai_call_logs`, DB.md 3.4).

- 호출 한 번에 한 행. 프롬프트와 응답 원문은 받지도 저장하지도 않는다. 메타데이터만 남긴다.
- 기록 실패는 LLM 결과에 영향을 주지 않는다. `GeminiClient`가 예외를 잡아 로그만 남긴다.
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AiCallLog, CallOutcome, CallPurpose

logger = logging.getLogger(__name__)

# DB.md: 모든 시각은 KST로 저장한다. 한국은 서머타임이 없어 고정 오프셋으로 충분하다.
KST = timezone(timedelta(hours=9), "KST")


def now_kst() -> datetime:
    """`DATETIME(6)` 열에 넣을 KST 시각 (시간대 정보 없음)."""
    return datetime.now(UTC).astimezone(KST).replace(tzinfo=None)


@dataclass(frozen=True, slots=True)
class CallLogEntry:
    """`ai_call_logs` 한 행. 열 이름과 같다(`id` 제외)."""

    request_id: int | None
    purpose: CallPurpose
    course_theme: str | None
    model: str
    prompt_version: str
    thinking_budget: int | None
    prompt_tokens: int | None
    output_tokens: int | None
    thoughts_tokens: int | None
    cached_tokens: int | None
    finish_reason: str | None
    latency_ms: int
    outcome: CallOutcome
    is_batch: bool = False
    violations_json: dict[str, Any] | None = None
    created_at: datetime = field(default_factory=now_kst)


class CallRecorder(Protocol):
    """호출 기록기. 구현은 실패하면 예외를 던져도 된다(호출하는 쪽이 삼킨다)."""

    async def record(self, entry: CallLogEntry) -> None: ...


class SqlCallRecorder:
    """`ai` 스키마의 `ai_call_logs`에 한 행씩 쓴다."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def record(self, entry: CallLogEntry) -> None:
        row = AiCallLog(
            request_id=entry.request_id,
            purpose=entry.purpose,
            course_theme=entry.course_theme,
            model=entry.model,
            prompt_version=entry.prompt_version,
            thinking_budget=entry.thinking_budget,
            is_batch=entry.is_batch,
            prompt_tokens=entry.prompt_tokens,
            output_tokens=entry.output_tokens,
            thoughts_tokens=entry.thoughts_tokens,
            cached_tokens=entry.cached_tokens,
            finish_reason=entry.finish_reason,
            latency_ms=entry.latency_ms,
            outcome=entry.outcome,
            violations_json=entry.violations_json,
            created_at=entry.created_at,
        )
        async with self._session_factory() as session, session.begin():
            session.add(row)


class MemoryCallRecorder:
    """테스트용: 기록을 리스트에 모은다."""

    def __init__(self) -> None:
        self.entries: list[CallLogEntry] = []

    async def record(self, entry: CallLogEntry) -> None:
        self.entries.append(entry)


class NullCallRecorder:
    """기록하지 않는다 (DB 없이 띄울 때)."""

    async def record(self, entry: CallLogEntry) -> None:
        return None
