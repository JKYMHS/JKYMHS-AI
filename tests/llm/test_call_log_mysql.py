"""마이그레이션과 `SqlCallRecorder` 통합 테스트: 임시 MySQL 컨테이너에서만 돈다.

기본 pytest에서는 건너뛴다. `RUN_MYSQL_TESTS=1`이면 이 테스트가 직접 `mysql:8.4` 컨테이너를
127.0.0.1의 빈 포트로 띄우고 다음을 확인한 뒤 컨테이너를 지운다.

1. `alembic upgrade 0001` → Gemini 때 형식의 행을 넣고 → `upgrade head`(0002):
   이름만 바꾼 열(`stop_reason`, `cache_read_tokens`)의 값이 남는다.
2. `alembic check`: 모델과 DB 사이에 autogenerate 차이가 없다.
3. 기록기로 한 행을 쓰고 읽는다.
4. `downgrade -1` → 0001의 열로 돌아오고 행이 남는다 → 다시 `upgrade head` → `alembic check`.
운영 DB 설정(`.env`의 `AI_DB_*`)은 쓰지 않는다. 접속 정보는 모두 이 컨테이너 값으로 덮어쓴다.

    RUN_MYSQL_TESTS=1 uv run pytest tests/llm/test_call_log_mysql.py
"""

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.db.engine import create_engine, create_session_factory
from app.db.models import AiCallLog, CallOutcome, CallPurpose
from app.llm.call_log import CallLogEntry, SqlCallRecorder

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_MYSQL_TESTS") != "1",
    reason="RUN_MYSQL_TESTS=1일 때만 임시 MySQL 컨테이너로 실행",
)

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "test-only"


def _docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(scope="module")
def mysql_settings() -> Iterator[Settings]:
    name = f"ai-calllog-test-{uuid.uuid4().hex[:8]}"
    _docker(
        "run", "-d", "--rm", "--name", name,
        "-e", f"MYSQL_ROOT_PASSWORD={PASSWORD}", "-e", "MYSQL_DATABASE=ai",
        "-p", "127.0.0.1::3306", "mysql:8.4",
    )  # fmt: skip
    try:
        port = int(_docker("port", name, "3306/tcp").splitlines()[0].rsplit(":", 1)[1])
        # 초기화 중 임시 서버는 TCP를 열지 않는다. TCP로 응답하면 준비된 것이다.
        deadline = time.monotonic() + 120
        while True:
            ping = subprocess.run(
                ["docker", "exec", name, "mysqladmin", "ping", "-h127.0.0.1",
                 "-uroot", f"-p{PASSWORD}", "--silent"],
                capture_output=True,
            )  # fmt: skip
            if ping.returncode == 0:
                break
            if time.monotonic() > deadline:
                pytest.fail("임시 MySQL이 120초 안에 준비되지 않음")
            time.sleep(1)

        yield Settings(
            _env_file=None,
            ai_db_host="127.0.0.1",
            ai_db_port=port,
            ai_db_user="root",
            ai_db_password=PASSWORD,
            ai_db_name="ai",
        )
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def _alembic(settings: Settings, *args: str) -> subprocess.CompletedProcess[str]:
    """이 컨테이너만 가리키는 환경으로 alembic을 실행한다 (`.env`의 DB 설정은 쓰지 않음)."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("AI_DB_", "JKYMHS_DB_"))
    }
    env |= {
        "AI_DB_HOST": settings.ai_db_host,
        "AI_DB_PORT": str(settings.ai_db_port),
        "AI_DB_USER": settings.ai_db_user,
        "AI_DB_PASSWORD": settings.ai_db_password.get_secret_value(),
        "AI_DB_NAME": settings.ai_db_name,
    }
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        check=True,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


async def _columns(engine: AsyncEngine, table: str) -> set[str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'ai' AND table_name = :table"
            ),
            {"table": table},
        )
        return {row[0] for row in rows}


async def _insert_gemini_era_rows(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO ai_call_logs (request_id, purpose, model, prompt_version, "
                "thinking_budget, prompt_tokens, output_tokens, thoughts_tokens, cached_tokens, "
                "finish_reason, latency_ms, outcome, created_at) VALUES (7, 'COMPOSE', "
                "'gemini-2.5-flash', '1', 0, 100, 20, 5, 64, 'STOP', 900, 'OK', "
                "'2026-11-29 10:00:00.000000')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO ai_call_daily_stats (stat_date, purpose, model, calls, errors, "
                "prompt_tokens, output_tokens, thoughts_tokens, cached_tokens, cost_usd, "
                "latency_p50_ms, latency_p95_ms) VALUES ('2026-11-29', 'COMPOSE', "
                "'gemini-2.5-flash', 3, 0, 300, 60, 15, 192, 0.0010, 800, 950)"
            )
        )


async def _write_and_read(engine: AsyncEngine) -> None:
    recorder = SqlCallRecorder(create_session_factory(engine))
    created_at = datetime(2026, 11, 30, 15, 4, 5, 123456)
    await recorder.record(
        CallLogEntry(
            request_id=9001,
            purpose=CallPurpose.COMPOSE,
            course_theme="relaxed",
            model="claude-sonnet-5-5",
            prompt_version="1",
            effort="medium",
            prompt_tokens=1200,
            output_tokens=300,
            cache_read_tokens=1024,
            cache_creation_tokens=256,
            stop_reason="end_turn",
            latency_ms=4321,
            outcome=CallOutcome.OK,
            created_at=created_at,
        )
    )
    await recorder.record(
        CallLogEntry(
            request_id=None,
            purpose=CallPurpose.PROFILE,
            course_theme=None,
            model="claude-sonnet-5-5",
            prompt_version="2",
            effort=None,
            prompt_tokens=None,
            output_tokens=None,
            cache_read_tokens=None,
            cache_creation_tokens=None,
            stop_reason=None,
            latency_ms=12000,
            outcome=CallOutcome.TIMEOUT,
        )
    )

    async with create_session_factory(engine)() as session:
        rows = (
            await session.scalars(
                select(AiCallLog)
                .where(AiCallLog.request_id.is_distinct_from(7))
                .order_by(AiCallLog.id)
            )
        ).all()

    ok, timeout = rows[-2:]
    assert ok.request_id == 9001
    assert ok.purpose is CallPurpose.COMPOSE
    assert ok.course_theme == "relaxed"
    assert ok.model == "claude-sonnet-5-5"
    assert ok.prompt_version == "1"
    assert ok.effort == "medium"
    assert ok.is_batch is False
    assert (ok.prompt_tokens, ok.output_tokens) == (1200, 300)
    assert (ok.cache_read_tokens, ok.cache_creation_tokens) == (1024, 256)
    assert ok.stop_reason == "end_turn"
    assert ok.latency_ms == 4321
    assert ok.outcome is CallOutcome.OK
    assert ok.violations_json is None
    assert ok.created_at == created_at  # DATETIME(6) 마이크로초까지

    assert timeout.request_id is None
    assert timeout.purpose is CallPurpose.PROFILE
    assert timeout.outcome is CallOutcome.TIMEOUT
    assert timeout.prompt_tokens is None
    assert timeout.stop_reason is None
    assert timeout.effort is None


CLAUDE_LOG_COLUMNS = {"effort", "stop_reason", "cache_read_tokens", "cache_creation_tokens"}
GEMINI_LOG_COLUMNS = {"thinking_budget", "finish_reason", "cached_tokens", "thoughts_tokens"}


async def test_migrations_and_recorder(mysql_settings: Settings) -> None:
    engine = create_engine(mysql_settings, null_pool=True)
    try:
        # 1. 0001에 Gemini 때 행을 넣고 0002로 올린다.
        _alembic(mysql_settings, "upgrade", "0001")
        await _insert_gemini_era_rows(engine)
        _alembic(mysql_settings, "upgrade", "head")

        logs = await _columns(engine, "ai_call_logs")
        assert logs >= CLAUDE_LOG_COLUMNS
        assert not logs & GEMINI_LOG_COLUMNS
        stats = await _columns(engine, "ai_call_daily_stats")
        assert {"cache_read_tokens", "cache_creation_tokens"} <= stats
        assert not {"thoughts_tokens", "cached_tokens"} & stats
        async with engine.connect() as conn:
            legacy = (
                await conn.execute(
                    text(
                        "SELECT stop_reason, cache_read_tokens, cache_creation_tokens, effort "
                        "FROM ai_call_logs WHERE request_id = 7"
                    )
                )
            ).one()
            legacy_stats = (
                await conn.execute(
                    text("SELECT cache_read_tokens, cache_creation_tokens FROM ai_call_daily_stats")
                )
            ).one()
        assert tuple(legacy) == ("STOP", 64, None, None)  # 이름만 바꾼 열은 값이 남는다
        assert tuple(legacy_stats) == (192, 0)

        # 2. 모델과 DB 사이 autogenerate 차이 없음
        _alembic(mysql_settings, "check")

        # 3. 기록기로 쓰고 읽기
        await _write_and_read(engine)

        # 4. 한 단계 되돌리고 다시 올리기
        _alembic(mysql_settings, "downgrade", "-1")
        logs = await _columns(engine, "ai_call_logs")
        assert logs >= GEMINI_LOG_COLUMNS
        assert not logs & CLAUDE_LOG_COLUMNS
        async with engine.connect() as conn:
            count = (await conn.execute(text("SELECT COUNT(*) FROM ai_call_logs"))).scalar_one()
            finish = (
                await conn.execute(
                    text("SELECT finish_reason FROM ai_call_logs WHERE request_id = 9001")
                )
            ).scalar_one()
        assert count == 3
        assert finish == "end_turn"

        _alembic(mysql_settings, "upgrade", "head")
        _alembic(mysql_settings, "check")
        await _write_and_read(engine)
    finally:
        await engine.dispose()
