"""매일 한 번 도는 운영 작업 (TRD 10, DB.md 3.8).

    python -m app.batch.daily          # 한 번 실행
    python -m app.batch.daily --loop   # 떠 있으면서 매일 04:00 KST에 실행
    python -m app.batch.daily --date 2026-12-03   # 그날의 집계만 다시 (삭제·알림 없음)

1. 전날(KST) `ai_call_logs`를 `ai_call_daily_stats`로 집계
2. `ai_call_logs`·`course_outputs`에서 90일 지난 행 삭제 (이 두 테이블만 지운다)
3. 오류율·p95·월 예산 알림

단계마다 따로 실패한다. DB 연결은 한 번에 하나만 쓴다. LLM은 호출하지 않는다.
"""

import argparse
import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, time, timedelta

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine

from app.batch.alerts import evaluate, notify
from app.batch.prices import load_prices, unknown_models
from app.batch.stats import (
    aggregate_day,
    compose_latencies,
    day_call_counts,
    day_models,
    month_cost,
)
from app.config import Settings, get_settings
from app.db.engine import create_engine, ensure_migration_target
from app.db.models import AiCallLog, CourseOutput
from app.llm.call_log import now_kst
from app.logging import configure_logging

logger = logging.getLogger("app.batch.daily")

RUN_AT = time(4, 0)  # KST
RETENTION_DAYS = 90
PURGE_BATCH_ROWS = 1000
"""한 트랜잭션에서 지우는 행 수. 서비스 중인 INSERT를 오래 막지 않게 나눠 지운다."""
_MAX_SLEEP_SEC = 60.0


async def purge_old(
    engine: AsyncEngine, now: datetime, *, batch_rows: int = PURGE_BATCH_ROWS
) -> dict[str, int]:
    """만든 지 90일이 지난 행을 지운다. 테이블 → 지운 행 수."""
    cutoff = now - timedelta(days=RETENTION_DAYS)
    deleted: dict[str, int] = {}
    async with engine.connect() as conn:
        for model in (AiCallLog, CourseOutput):
            statement = (
                delete(model)
                .where(model.created_at < cutoff)
                .with_dialect_options(mysql_limit=batch_rows)
            )
            total = 0
            while True:
                count = (await conn.execute(statement)).rowcount
                await conn.commit()
                total += count
                if count < batch_rows:
                    break
            deleted[model.__tablename__] = total
    return deleted


Step = Callable[[], Awaitable[bool]]


async def _aggregate(engine: AsyncEngine, day: date) -> bool:
    rows = await aggregate_day(engine, day, load_prices())
    logger.info("daily stats written", extra={"stat_date": day, "rows": rows})
    return True


async def _purge(engine: AsyncEngine, now: datetime) -> bool:
    logger.info("old rows deleted", extra=await purge_old(engine, now))
    return True


async def _alert(engine: AsyncEngine, settings: Settings, day: date) -> bool:
    prices = load_prices()
    calls, errors = await day_call_counts(engine, day)
    messages = evaluate(
        calls=calls,
        errors=errors,
        compose_latencies=await compose_latencies(engine, day),
        month_cost=await month_cost(engine, day, prices),
        budget_usd=settings.llm_monthly_budget_usd,
        unknown_models=unknown_models(await day_models(engine, day), prices),
    )
    return await notify(day, messages, settings.alert_webhook_url.get_secret_value())


async def _run_steps(
    settings: Settings, day: date, plan: Callable[[AsyncEngine], list[tuple[str, Step]]]
) -> bool:
    """단계를 차례로 실행한다. 한 단계가 실패해도 나머지는 실행하고, 하나라도 실패하면 False."""
    if not settings.ai_db_user:
        logger.error("AI_DB_USER가 비어 있어 실행하지 않습니다")
        return False
    ensure_migration_target(settings)  # `ai` 스키마가 아니면 아무것도 지우거나 쓰지 않는다
    engine = create_engine(settings, null_pool=True)
    ok = True
    try:
        for name, step in plan(engine):
            try:
                ok = await step() and ok
            except Exception:
                ok = False
                logger.exception("daily step failed", extra={"step": name, "stat_date": day})
    finally:
        await engine.dispose()
    return ok


async def run_once(settings: Settings, *, now: datetime | None = None) -> bool:
    """전날 분을 처리한다. 모든 단계가 성공하면(웹훅 전송 포함) True. `now`는 KST."""
    now = now or now_kst()
    day = now.date() - timedelta(days=1)
    return await _run_steps(
        settings,
        day,
        lambda engine: [
            ("aggregate", lambda: _aggregate(engine, day)),
            ("purge", lambda: _purge(engine, now)),
            ("alert", lambda: _alert(engine, settings, day)),
        ],
    )


async def run_aggregate(settings: Settings, day: date) -> bool:
    """`day`의 집계만 다시 한다. 삭제와 알림은 하지 않는다."""
    return await _run_steps(
        settings, day, lambda engine: [("aggregate", lambda: _aggregate(engine, day))]
    )


def next_run(now: datetime) -> datetime:
    """`now` 뒤의 첫 04:00."""
    today = datetime.combine(now.date(), RUN_AT)
    return today if now < today else today + timedelta(days=1)


async def run_loop(
    job: Callable[[], Awaitable[bool]],
    *,
    now: Callable[[], datetime] = now_kst,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """매일 04:00에 `job`을 실행한다. 실패해도 멈추지 않는다."""
    target = next_run(now())
    while True:
        logger.info("next run", extra={"at": target.isoformat()})
        # 짧게 나눠 자며 벽시계를 다시 본다 (일찍 깨거나 시계가 바뀌어도 04:00에 한 번).
        while (remaining := (target - now()).total_seconds()) > 0:
            await sleep(min(remaining, _MAX_SLEEP_SEC))
        try:
            await job()
        except Exception:
            logger.exception("daily job failed")
        target = next_run(max(now(), target))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.batch.daily")
    parser.add_argument("--loop", action="store_true", help="매일 04:00 KST에 실행")
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="그날의 집계만 다시 한다 (삭제·알림 없음). --loop와 같이 쓸 수 없다",
    )
    args = parser.parse_args(argv)
    if args.loop and args.date:
        parser.error("--date는 --loop와 같이 쓸 수 없습니다")
    settings = get_settings()
    configure_logging(settings.log_level)
    if args.loop:
        asyncio.run(run_loop(lambda: run_once(settings)))
        return 0
    try:
        if args.date:
            ok = asyncio.run(run_aggregate(settings, args.date))
        else:
            ok = asyncio.run(run_once(settings))
        return 0 if ok else 1
    except Exception:
        logger.exception("daily job failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
