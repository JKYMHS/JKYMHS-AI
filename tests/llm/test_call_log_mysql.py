"""`SqlCallRecorder` 통합 테스트: 임시 MySQL 컨테이너에서만 돈다.

기본 pytest에서는 건너뛴다. `RUN_MYSQL_TESTS=1`이면 이 테스트가 직접 `mysql:8.4` 컨테이너를
127.0.0.1의 빈 포트로 띄우고, `alembic upgrade head` 뒤 한 행을 쓰고 읽은 다음 컨테이너를 지운다.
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
from sqlalchemy import select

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

        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("AI_DB_", "JKYMHS_DB_"))
        }
        db_env = {
            "AI_DB_HOST": "127.0.0.1",
            "AI_DB_PORT": str(port),
            "AI_DB_USER": "root",
            "AI_DB_PASSWORD": PASSWORD,
            "AI_DB_NAME": "ai",
        }
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            check=True,
            cwd=ROOT,
            env=env | db_env,
        )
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


async def test_sql_recorder_writes_one_row(mysql_settings: Settings) -> None:
    engine = create_engine(mysql_settings, null_pool=True)
    try:
        recorder = SqlCallRecorder(create_session_factory(engine))
        created_at = datetime(2026, 11, 30, 15, 4, 5, 123456)
        entry = CallLogEntry(
            request_id=9001,
            purpose=CallPurpose.COMPOSE,
            course_theme="relaxed",
            model="gemini-test-model",
            prompt_version="1",
            thinking_budget=0,
            prompt_tokens=1200,
            output_tokens=300,
            thoughts_tokens=0,
            cached_tokens=1024,
            finish_reason="STOP",
            latency_ms=4321,
            outcome=CallOutcome.OK,
            created_at=created_at,
        )
        await recorder.record(entry)
        await recorder.record(
            CallLogEntry(
                request_id=None,
                purpose=CallPurpose.PROFILE,
                course_theme=None,
                model="gemini-batch-model",
                prompt_version="2",
                thinking_budget=None,
                prompt_tokens=None,
                output_tokens=None,
                thoughts_tokens=None,
                cached_tokens=None,
                finish_reason=None,
                latency_ms=12000,
                outcome=CallOutcome.TIMEOUT,
            )
        )

        async with create_session_factory(engine)() as session:
            rows = (await session.scalars(select(AiCallLog).order_by(AiCallLog.id))).all()

        assert len(rows) == 2
        ok, timeout = rows
        assert ok.request_id == 9001
        assert ok.purpose is CallPurpose.COMPOSE
        assert ok.course_theme == "relaxed"
        assert ok.model == "gemini-test-model"
        assert ok.prompt_version == "1"
        assert ok.thinking_budget == 0
        assert ok.is_batch is False
        assert (ok.prompt_tokens, ok.output_tokens) == (1200, 300)
        assert (ok.thoughts_tokens, ok.cached_tokens) == (0, 1024)
        assert ok.finish_reason == "STOP"
        assert ok.latency_ms == 4321
        assert ok.outcome is CallOutcome.OK
        assert ok.violations_json is None
        assert ok.created_at == created_at  # DATETIME(6) 마이크로초까지

        assert timeout.request_id is None
        assert timeout.purpose is CallPurpose.PROFILE
        assert timeout.outcome is CallOutcome.TIMEOUT
        assert timeout.prompt_tokens is None
        assert timeout.finish_reason is None
    finally:
        await engine.dispose()
