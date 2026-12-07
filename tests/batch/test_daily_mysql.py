"""매일 작업을 실제 MySQL에서: 임시 `mysql:8.4` 컨테이너에서만 돈다.

운영 DB 설정(`.env`의 `AI_DB_*`)은 쓰지 않는다. 컨테이너는 테스트가 끝나면 지운다.

    RUN_MYSQL_TESTS=1 uv run pytest tests/batch/test_daily_mysql.py
"""

import logging
import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.batch.daily import purge_old, run_aggregate, run_once
from app.batch.prices import load_prices
from app.batch.stats import month_cost
from app.config import Settings
from app.db.engine import create_engine, create_session_factory
from app.db.models import (
    AiCallDailyStat,
    AiCallLog,
    Base,
    CallOutcome,
    CallPurpose,
    CourseOutput,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_MYSQL_TESTS") != "1",
    reason="RUN_MYSQL_TESTS=1일 때만 임시 MySQL 컨테이너로 실행",
)

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "test-only"
MODEL = "claude-sonnet-5-5"
NOW = datetime(2026, 12, 4, 4, 0)
DAY = date(2026, 12, 3)
MIDNIGHT = datetime(2026, 12, 3)


def _docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(scope="module")
def settings() -> Iterator[Settings]:
    name = f"t4-3-mysql-test-{uuid.uuid4().hex[:8]}"
    _docker(
        "run", "-d", "--rm", "--name", name,
        "-e", f"MYSQL_ROOT_PASSWORD={PASSWORD}", "-e", "MYSQL_DATABASE=ai",
        "-p", "127.0.0.1::3306", "mysql:8.4",
    )  # fmt: skip
    try:
        port = int(_docker("port", name, "3306/tcp").splitlines()[0].rsplit(":", 1)[1])
        deadline = time.monotonic() + 120
        while subprocess.run(
            ["docker", "exec", name, "mysqladmin", "ping", "-h127.0.0.1",
             "-uroot", f"-p{PASSWORD}", "--silent"],
            capture_output=True,
        ).returncode:  # fmt: skip
            if time.monotonic() > deadline:
                pytest.fail("임시 MySQL이 120초 안에 준비되지 않음")
            time.sleep(1)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AI_DB_", "JKYMHS_"))}
        env |= {
            "AI_DB_HOST": "127.0.0.1",
            "AI_DB_PORT": str(port),
            "AI_DB_USER": "root",
            "AI_DB_PASSWORD": PASSWORD,
            "AI_DB_NAME": "ai",
        }
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            check=True, cwd=ROOT, env=env, capture_output=True,
        )  # fmt: skip
        yield Settings(
            _env_file=None,
            ai_db_host="127.0.0.1",
            ai_db_port=port,
            ai_db_user="root",
            ai_db_password=PASSWORD,
            ai_db_name="ai",
            llm_monthly_budget_usd=None,
        )
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.fixture
async def engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(settings, null_pool=True)
    async with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            await conn.execute(delete(table))
    yield engine
    await engine.dispose()


def _call(at: datetime, **overrides: Any) -> AiCallLog:
    values: dict[str, Any] = {
        "request_id": 1,
        "purpose": CallPurpose.COMPOSE,
        "model": MODEL,
        "prompt_version": "1",
        "prompt_tokens": 1000,
        "output_tokens": 100,
        "cache_read_tokens": 2000,
        "cache_creation_tokens": 400,
        "latency_ms": 1000,
        "outcome": CallOutcome.OK,
        "created_at": at,
    }
    values.update(overrides)
    return AiCallLog(**values)


def _output(request_id: int, at: datetime, *, attempt: int = 1, latency_ms: int = 5000) -> Any:
    return CourseOutput(
        request_id=request_id,
        attempt=attempt,
        courses_json=[],
        overlap_max=Decimal("0.000"),
        candidate_count=40,
        latency_ms=latency_ms,
        created_at=at,
    )


async def _add(engine: AsyncEngine, *rows: Any) -> None:
    async with create_session_factory(engine)() as session, session.begin():
        session.add_all(rows)


async def _stats(engine: AsyncEngine) -> list[AiCallDailyStat]:
    async with create_session_factory(engine)() as session:
        query = select(AiCallDailyStat).order_by(
            AiCallDailyStat.stat_date, AiCallDailyStat.purpose, AiCallDailyStat.model
        )
        return list(await session.scalars(query))


async def _count(engine: AsyncEngine, model: type[Base]) -> int:
    async with engine.connect() as conn:
        return int((await conn.execute(select(func.count()).select_from(model))).scalar_one())


def _snapshot(stat: AiCallDailyStat) -> dict[str, Any]:
    return {c.name: getattr(stat, c.name) for c in AiCallDailyStat.__table__.columns}


async def _seed_day(engine: AsyncEngine) -> None:
    await _add(
        engine,
        # 날짜 경계: 전날 00:00과 23:59:59.999999는 넣고, 그 앞뒤는 뺀다.
        _call(MIDNIGHT, latency_ms=100),
        _call(MIDNIGHT + timedelta(days=1, microseconds=-1), latency_ms=400),
        _call(MIDNIGHT + timedelta(hours=9), latency_ms=200),
        _call(
            MIDNIGHT + timedelta(hours=10),
            latency_ms=12000,
            outcome=CallOutcome.TIMEOUT,
            prompt_tokens=None,
            output_tokens=None,
            cache_read_tokens=None,
            cache_creation_tokens=None,
        ),
        _call(MIDNIGHT + timedelta(hours=11), purpose=CallPurpose.PROFILE, is_batch=True),
        _call(MIDNIGHT - timedelta(microseconds=1)),
        _call(MIDNIGHT + timedelta(days=1)),
        # 요청 1·2·3·4 중 2는 당일, 4는 자정을 넘겨 재요청
        _output(1, MIDNIGHT + timedelta(hours=9)),
        _output(2, MIDNIGHT + timedelta(hours=10)),
        _output(2, MIDNIGHT + timedelta(hours=10, seconds=20), attempt=2),
        _output(3, MIDNIGHT + timedelta(hours=11)),
        _output(4, MIDNIGHT + timedelta(hours=23, minutes=59, seconds=50)),
        _output(4, MIDNIGHT + timedelta(days=1, seconds=5), attempt=2),
        _output(5, MIDNIGHT - timedelta(hours=1)),
    )


async def test_aggregates_yesterday_and_rerun_is_identical(
    settings: Settings, engine: AsyncEngine
) -> None:
    await _seed_day(engine)

    assert await run_once(settings, now=NOW)
    first = [_snapshot(s) for s in await _stats(engine)]

    compose, profile = first
    assert compose == {
        "stat_date": DAY,
        "purpose": "COMPOSE",
        "model": MODEL,
        "calls": 4,
        "errors": 1,
        "prompt_tokens": 3000,
        "output_tokens": 300,
        "cache_read_tokens": 6000,
        "cache_creation_tokens": 1200,
        # 3 × (1000×2 + 100×10 + 400×2.5 + 2000×0.1) / 1e6 = 0.0126
        "cost_usd": Decimal("0.0126"),
        "latency_p50_ms": 200,
        "latency_p95_ms": 12000,
        "first_pass_rate": Decimal("0.500"),
    }
    assert (profile["purpose"], profile["calls"]) == ("PROFILE", 1)
    assert profile["cost_usd"] == Decimal("0.0021")
    assert profile["first_pass_rate"] is None

    assert await run_once(settings, now=NOW + timedelta(hours=1))
    assert [_snapshot(s) for s in await _stats(engine)] == first


async def test_rerun_overwrites_with_late_rows(settings: Settings, engine: AsyncEngine) -> None:
    await _add(engine, _call(MIDNIGHT + timedelta(hours=1)))
    assert await run_once(settings, now=NOW)
    await _add(engine, _call(MIDNIGHT + timedelta(hours=2), latency_ms=3000))
    assert await run_once(settings, now=NOW)

    [stat] = await _stats(engine)
    assert (stat.calls, stat.latency_p95_ms, stat.prompt_tokens) == (2, 3000, 2000)


async def test_month_cost_covers_month_to_the_day(engine: AsyncEngine) -> None:
    million = {
        "prompt_tokens": 1_000_000,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    }
    await _add(
        engine,
        _call(datetime(2026, 11, 30, 23, 59, 59), **million),
        _call(datetime(2026, 12, 1), **million),
        _call(datetime(2026, 12, 3, 23, 59, 59), is_batch=True, **million),
        _call(datetime(2026, 12, 4), **million),
    )
    assert await month_cost(engine, DAY, load_prices()) == Decimal("3")


async def test_empty_day(
    settings: Settings, engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert await run_once(settings, now=NOW)
    assert await _stats(engine) == []
    assert not [r for r in caplog.records if r.name.startswith("app.")]


async def test_purge_at_ninety_days_in_small_batches(engine: AsyncEngine) -> None:
    cutoff = NOW - timedelta(days=90)
    old = [cutoff - timedelta(microseconds=1), *(cutoff - timedelta(days=d) for d in range(1, 5))]
    kept = [cutoff, cutoff + timedelta(microseconds=1), NOW]
    await _add(
        engine,
        *(_call(at) for at in old + kept),
        *(_output(i, at) for i, at in enumerate(old + kept)),
        AiCallDailyStat(
            stat_date=date(2026, 1, 1),
            purpose="COMPOSE",
            model=MODEL,
            calls=1,
            errors=0,
            prompt_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            cost_usd=Decimal(0),
            latency_p50_ms=1,
            latency_p95_ms=1,
        ),
    )

    deleted = await purge_old(engine, NOW, batch_rows=2)  # 5행 → 2 + 2 + 1

    assert deleted == {"ai_call_logs": 5, "course_outputs": 5}
    async with engine.connect() as conn:
        for table in ("ai_call_logs", "course_outputs"):
            rows = await conn.execute(text(f"SELECT created_at FROM {table} ORDER BY 1"))
            assert [r[0] for r in rows] == kept
    assert await _count(engine, AiCallDailyStat) == 1  # 집계는 계속 보관


async def test_webhook_failure_does_not_stop_the_job(
    settings: Settings, engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    await _add(
        engine,
        *(
            _call(MIDNIGHT + timedelta(minutes=i), outcome=CallOutcome.ERROR, latency_ms=100)
            for i in range(20)
        ),
        *(_output(i, MIDNIGHT + timedelta(minutes=i), latency_ms=15000) for i in range(20)),
        _call(NOW - timedelta(days=91)),
    )
    broken = settings.model_copy(
        update={
            "alert_webhook_url": Settings(
                _env_file=None, alert_webhook_url="http://127.0.0.1:1/SECRET-TOKEN"
            ).alert_webhook_url,
            "llm_monthly_budget_usd": 0.05,
        }
    )

    with caplog.at_level(logging.DEBUG):
        assert not await run_once(broken, now=NOW)  # 웹훅 실패는 종료 코드에 드러난다

    assert [s.calls for s in await _stats(engine)] == [20]
    assert await _count(engine, AiCallLog) == 20  # 91일 된 행은 지움
    [warning] = [r for r in caplog.records if "alerts" in vars(r)]
    alerts = " / ".join(vars(warning)["alerts"])
    assert "오류율 100.0%" in alerts
    assert "p95 15.0초" in alerts
    assert "SECRET-TOKEN" not in "".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)


async def test_failed_step_does_not_block_the_others(
    settings: Settings, engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    await _add(engine, _call(NOW - timedelta(days=91)), _call(MIDNIGHT))
    async with engine.begin() as conn:
        await conn.execute(text("RENAME TABLE ai_call_daily_stats TO stats_away"))
    try:
        with caplog.at_level(logging.ERROR):
            assert not await run_once(settings, now=NOW)
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("RENAME TABLE stats_away TO ai_call_daily_stats"))

    assert await _count(engine, AiCallLog) == 1  # 집계가 실패해도 삭제는 했다
    assert [vars(r)["step"] for r in caplog.records if "step" in vars(r)] == ["aggregate"]


async def test_webhook_failure_makes_the_run_fail_but_aggregation_is_done(
    settings: Settings, engine: AsyncEngine
) -> None:
    await _add(engine, *(_call(MIDNIGHT, outcome=CallOutcome.ERROR) for _ in range(20)))
    broken = settings.model_copy(
        update={
            "alert_webhook_url": Settings(
                _env_file=None, alert_webhook_url="http://127.0.0.1:1/hook"
            ).alert_webhook_url
        }
    )

    assert not await run_once(broken, now=NOW)
    assert [s.calls for s in await _stats(engine)] == [20]


async def test_unknown_model_cost_zero_and_alert(
    settings: Settings, engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    await _add(engine, _call(MIDNIGHT, model="claude-z"), _call(MIDNIGHT, model=MODEL))

    with caplog.at_level(logging.WARNING):
        assert await run_once(settings, now=NOW)

    costs = {s.model: s.cost_usd for s in await _stats(engine)}
    assert costs["claude-z"] == Decimal("0")
    assert costs[MODEL] > 0
    [warning] = [r for r in caplog.records if "alerts" in vars(r)]
    assert vars(warning)["alerts"] == ["단가 없는 모델: claude-z (비용 0으로 계산)"]


async def test_aggregate_only_does_not_purge_or_alert(
    settings: Settings, engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    old = NOW - timedelta(days=100)
    await _add(
        engine,
        *(_call(MIDNIGHT, outcome=CallOutcome.ERROR, model="claude-z") for _ in range(20)),
        _call(old),
    )

    with caplog.at_level(logging.WARNING):
        assert await run_aggregate(settings, DAY)

    assert [s.calls for s in await _stats(engine)] == [20]
    assert await _count(engine, AiCallLog) == 21  # 지우지 않음
    assert not [r for r in caplog.records if "alerts" in vars(r)]  # 알리지 않음
