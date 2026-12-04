"""임시 MySQL 컨테이너 (`RUN_MYSQL_TESTS=1`일 때만 쓴다).

운영 DB 설정(`.env`의 `AI_DB_*`)은 쓰지 않는다. 접속 정보는 모두 이 컨테이너 값으로 덮어쓴다.
"""

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.config import Settings

requires_mysql = pytest.mark.skipif(
    os.environ.get("RUN_MYSQL_TESTS") != "1",
    reason="RUN_MYSQL_TESTS=1일 때만 임시 MySQL 컨테이너로 실행",
)

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "test-only"


def _docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(scope="module")
def mysql_settings() -> Iterator[Settings]:
    name = f"ai-mysql-test-{uuid.uuid4().hex[:8]}"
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


def alembic(settings: Settings, *args: str) -> subprocess.CompletedProcess[str]:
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
