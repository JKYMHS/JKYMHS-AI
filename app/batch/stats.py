"""`ai_call_logs` → `ai_call_daily_stats` 집계와 알림에 쓰는 값 (DB.md 3.5).

모든 시각은 KST로 저장되어 있으므로 날짜 경계는 저장된 값 그대로 자른다.
집계 행은 덮어쓰기만 하고 지우지 않는다. 같은 날을 다시 집계해도 결과가 같다.
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import ColumnElement, and_, case, func, select
from sqlalchemy.dialects.mysql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.orm import InstrumentedAttribute

from app.batch.prices import ModelPrice, Usage, total_cost
from app.db.models import AiCallDailyStat, AiCallLog, CallOutcome, CallPurpose, CourseOutput

# REPAIRED는 고쳐서 쓴 응답이므로 오류가 아니다.
ERROR_OUTCOMES = (
    CallOutcome.INVALID,
    CallOutcome.TIMEOUT,
    CallOutcome.RATE_LIMITED,
    CallOutcome.ERROR,
)


@dataclass(frozen=True, slots=True)
class CallRow:
    """`ai_call_logs`에서 집계에 쓰는 열."""

    purpose: CallPurpose
    model: str
    outcome: CallOutcome
    latency_ms: int
    is_batch: bool
    prompt_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_creation_tokens: int | None

    def usage(self) -> Usage:
        return Usage(
            model=self.model,
            is_batch=self.is_batch,
            input_tokens=self.prompt_tokens or 0,
            output_tokens=self.output_tokens or 0,
            cache_write_tokens=self.cache_creation_tokens or 0,
            cache_read_tokens=self.cache_read_tokens or 0,
        )


def percentile(values: Sequence[int], percent: int) -> int:
    """nearest-rank 백분위. `values`는 비어 있지 않아야 한다."""
    rank = -(-percent * len(values) // 100)  # 올림
    return sorted(values)[max(rank, 1) - 1]


def first_pass_rate(first: set[int], retried: set[int]) -> Decimal | None:
    """첫 호출한 요청 중 재요청(`attempt = 2`) 없이 끝난 비율. 첫 호출이 없으면 None."""
    if not first:
        return None
    return (Decimal(len(first - retried)) / len(first)).quantize(Decimal("0.001"))


def summarize(
    day: date,
    rows: Sequence[CallRow],
    compose_first_pass_rate: Decimal | None,
    prices: dict[str, ModelPrice],
) -> list[dict[str, Any]]:
    """용도·모델마다 `ai_call_daily_stats` 한 행."""
    groups: dict[tuple[CallPurpose, str], list[CallRow]] = defaultdict(list)
    for row in rows:
        groups[row.purpose, row.model].append(row)

    stats = []
    for (purpose, model), calls in sorted(groups.items()):
        usages = [call.usage() for call in calls]
        latencies = [call.latency_ms for call in calls]
        stats.append(
            {
                "stat_date": day,
                "purpose": purpose.value,
                "model": model,
                "calls": len(calls),
                "errors": sum(call.outcome in ERROR_OUTCOMES for call in calls),
                "prompt_tokens": sum(u.input_tokens for u in usages),
                "output_tokens": sum(u.output_tokens for u in usages),
                "cache_read_tokens": sum(u.cache_read_tokens for u in usages),
                "cache_creation_tokens": sum(u.cache_write_tokens for u in usages),
                "cost_usd": total_cost(usages, prices).quantize(Decimal("0.0001"), ROUND_HALF_UP),
                "latency_p50_ms": percentile(latencies, 50),
                "latency_p95_ms": percentile(latencies, 95),
                "first_pass_rate": compose_first_pass_rate
                if purpose is CallPurpose.COMPOSE
                else None,
            }
        )
    return stats


def _on_day(column: InstrumentedAttribute[datetime], day: date) -> ColumnElement[bool]:
    start = datetime.combine(day, time.min)
    return and_(column >= start, column < start + timedelta(days=1))


async def _request_ids(conn: AsyncConnection, *where: ColumnElement[bool]) -> set[int]:
    return set(await conn.scalars(select(CourseOutput.request_id).where(*where).distinct()))


async def aggregate_day(engine: AsyncEngine, day: date, prices: dict[str, ModelPrice]) -> int:
    """`day`의 호출을 집계해 덮어쓴다. 쓴 행 수를 돌려준다."""
    log = AiCallLog
    columns = (
        log.purpose,
        log.model,
        log.outcome,
        log.latency_ms,
        log.is_batch,
        log.prompt_tokens,
        log.output_tokens,
        log.cache_read_tokens,
        log.cache_creation_tokens,
    )
    async with engine.begin() as conn:
        result = await conn.execute(select(*columns).where(_on_day(log.created_at, day)))
        rows = [CallRow(*row) for row in result]
        first = await _request_ids(
            conn, CourseOutput.attempt == 1, _on_day(CourseOutput.created_at, day)
        )
        # 재요청은 자정을 넘겨 올 수 있으므로 날짜는 앞쪽만 자른다.
        retried = await _request_ids(
            conn,
            CourseOutput.attempt == 2,
            CourseOutput.created_at >= datetime.combine(day, time.min),
        )
        stats = summarize(day, rows, first_pass_rate(first, retried), prices)
        if stats:
            statement = insert(AiCallDailyStat).values(stats)
            keys = {c.name for c in AiCallDailyStat.__table__.primary_key}
            await conn.execute(
                statement.on_duplicate_key_update(
                    {name: statement.inserted[name] for name in stats[0] if name not in keys}
                )
            )
    return len(stats)


async def day_call_counts(engine: AsyncEngine, day: date) -> tuple[int, int]:
    """`day`의 (LLM 호출 수, 오류 수)."""
    errors = func.sum(case((AiCallLog.outcome.in_(ERROR_OUTCOMES), 1), else_=0))
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                select(func.count(), errors).where(_on_day(AiCallLog.created_at, day))
            )
        ).one()
    return int(row[0]), int(row[1] or 0)


async def day_models(engine: AsyncEngine, day: date) -> list[str]:
    """`day`의 호출에 기록된 모델 이름 (중복 없이)."""
    async with engine.connect() as conn:
        return list(
            await conn.scalars(
                select(AiCallLog.model).where(_on_day(AiCallLog.created_at, day)).distinct()
            )
        )


async def compose_latencies(engine: AsyncEngine, day: date) -> list[int]:
    """`day`의 코스 구성 전체 시간(`course_outputs.latency_ms`).

    LLM 호출 하나의 시간은 타임아웃(`COMPOSE_CALL_TIMEOUT_SEC`=12초)에서 끊기므로
    12초 알림에는 요청 전체 시간을 쓴다. 코스를 못 만든 요청(시간 초과 등으로 Spring이 기본 코스로
    바꾼 것)은 `course_outputs`에 행이 없어 이 p95에서 빠지고, 호출 오류율로만 잡힌다.
    """
    async with engine.connect() as conn:
        return list(
            await conn.scalars(
                select(CourseOutput.latency_ms).where(_on_day(CourseOutput.created_at, day))
            )
        )


async def month_cost(engine: AsyncEngine, day: date, prices: dict[str, ModelPrice]) -> Decimal:
    """`day`가 속한 달의 1일부터 `day`까지의 비용.

    집계 표가 아니라 호출 기록(90일 보관)에서 계산해, 집계를 거른 날이 있어도 빠지지 않는다.
    """
    log = AiCallLog
    start = datetime.combine(day.replace(day=1), time.min)
    end = datetime.combine(day, time.min) + timedelta(days=1)
    query = (
        select(
            log.model,
            log.is_batch,
            func.sum(log.prompt_tokens),
            func.sum(log.output_tokens),
            func.sum(log.cache_creation_tokens),
            func.sum(log.cache_read_tokens),
        )
        .where(log.created_at >= start, log.created_at < end)
        .group_by(log.model, log.is_batch)
    )
    async with engine.connect() as conn:
        result = await conn.execute(query)
        usages = [
            Usage(model, bool(is_batch), *(int(n or 0) for n in tokens))
            for model, is_batch, *tokens in result
        ]
    return total_cost(usages, prices)
