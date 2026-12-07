"""Claude Message Batches API 호출 (TRD 7.1 ③).

묶음 하나를 만들고, 끝날 때까지 기다린 뒤, 결과를 `custom_id`로 맞춰 돌려준다.
결과 파일의 순서는 요청 순서와 같지 않다.

- 요청 인자는 `ClaudeClient`와 같은 방식이다(구조화 출력, effort, 시스템 프롬프트 캐시 지점).
- Batches는 `fallbacks`를 받지 않으므로 보내지 않는다. 거절은 그 장소의 실패로 남는다.
- 프롬프트·응답 원문은 로그에 남기지 않는다.
"""

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass

import anthropic
from anthropic.types import Usage
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages import MessageBatchIndividualResponse
from anthropic.types.messages.batch_create_params import Request
from pydantic import BaseModel

from app.config import Effort
from app.db.models import CallOutcome
from app.llm.claude import json_schema, parse_response

logger = logging.getLogger(__name__)

# 상태 조회가 잇따라 실패하면 포기한다. 한 번의 조회 안에서도 SDK가 재시도한다.
_MAX_POLL_ERRORS = 10
# 종료 중에 취소 요청을 기다리는 시간
_CANCEL_TIMEOUT_SEC = 10.0


@dataclass(frozen=True, slots=True)
class BatchItem[T: BaseModel]:
    outcome: CallOutcome
    value: T | None = None
    # 실패 사유 요약. 원문은 담지 않는다.
    error: str | None = None
    # 아래는 응답을 받은(`succeeded`) 호출만 있다.
    model: str | None = None
    stop_reason: str | None = None
    usage: Usage | None = None


@dataclass(frozen=True, slots=True)
class BatchResult[T: BaseModel]:
    batch_id: str
    # 묶음을 만들 때부터 결과를 다 읽을 때까지
    latency_ms: int
    # 보낸 `custom_id`가 모두 있다.
    items: dict[str, BatchItem[T]]


async def run_batch[T: BaseModel](
    client: anthropic.AsyncAnthropic,
    users: Mapping[str, str],
    *,
    system: str,
    schema: type[T],
    model: str,
    effort: Effort,
    max_tokens: int,
    poll_sec: float,
) -> BatchResult[T]:
    """`users`(`custom_id` → 사용자 메시지)를 묶음 하나로 처리한다."""
    started = time.perf_counter()
    requests = [
        Request(
            custom_id=custom_id,
            params=MessageCreateParamsNonStreaming(
                model=model,
                max_tokens=max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user}],
                output_config={
                    "effort": effort,
                    "format": {"type": "json_schema", "schema": json_schema(schema)},
                },
                thinking={"type": "adaptive"},
            ),
        )
        for custom_id, user in users.items()
    ]
    batch = await client.messages.batches.create(requests=requests)
    logger.info("batch created", extra={"batch_id": batch.id, "requests": len(requests)})
    try:
        await _wait(client, batch.id, poll_sec)
    except BaseException:
        # 기다리다 멈추면(취소·종료 신호 포함) 결과를 받을 사람 없는 묶음이 과금되지 않게 취소한다.
        await _cancel(client, batch.id)
        raise

    items: dict[str, BatchItem[T]] = {}
    async for line in await client.messages.batches.results(batch.id):
        items[line.custom_id] = _item(line, schema)
    for custom_id in users:
        items.setdefault(custom_id, BatchItem(outcome=CallOutcome.ERROR, error="no result"))
    latency_ms = round((time.perf_counter() - started) * 1000)
    logger.info("batch ended", extra={"batch_id": batch.id, "latency_ms": latency_ms})
    return BatchResult(batch_id=batch.id, latency_ms=latency_ms, items=items)


async def _cancel(client: anthropic.AsyncAnthropic, batch_id: str) -> None:
    """묶음 취소를 한 번 시도한다. 실패해도 원래 예외를 가리지 않는다."""
    try:
        async with asyncio.timeout(_CANCEL_TIMEOUT_SEC):
            await client.messages.batches.cancel(batch_id)
        logger.info("batch canceled", extra={"batch_id": batch_id})
    except Exception as exc:
        logger.warning(
            "batch cancel failed", extra={"batch_id": batch_id, "error": type(exc).__name__}
        )


async def _wait(client: anthropic.AsyncAnthropic, batch_id: str, poll_sec: float) -> None:
    """처리가 끝날 때까지 조회한다. 묶음은 24시간 안에 반드시 끝난다(만료)."""
    errors = 0
    while True:
        try:
            batch = await client.messages.batches.retrieve(batch_id)
        except (
            anthropic.APIConnectionError,
            anthropic.RateLimitError,
            anthropic.InternalServerError,
        ) as exc:
            # 이미 만든 묶음은 비용이 드므로 잠깐의 오류로 버리지 않는다.
            errors += 1
            if errors >= _MAX_POLL_ERRORS:
                raise
            logger.warning(
                "batch status check failed",
                extra={"batch_id": batch_id, "error": type(exc).__name__},
            )
        else:
            errors = 0
            if batch.processing_status == "ended":
                return
        await asyncio.sleep(poll_sec)


def _item[T: BaseModel](line: MessageBatchIndividualResponse, schema: type[T]) -> BatchItem[T]:
    result = line.result
    if result.type == "errored":
        return BatchItem(outcome=CallOutcome.ERROR, error=f"errored: {result.error.error.type}")
    if result.type != "succeeded":
        return BatchItem(outcome=CallOutcome.ERROR, error=result.type)
    message = result.message
    outcome, value, error = parse_response(message, schema)
    return BatchItem(
        outcome=outcome,
        value=value,
        error=error,
        model=str(message.model),
        stop_reason=message.stop_reason,
        usage=message.usage,
    )
