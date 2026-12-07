"""임시 MySQL에 `jkymhs` 테이블을 만들어 `python -m app.eval.courses --dry-run`을 실행한다.

기본 pytest에서는 건너뛴다. 테이블은 Spring 엔티티(`Content`, `ContentDetail`,
`TourClassification`, `Region`)의 열을 따른다(평가가 읽지 않는 외래 키·인덱스는 뺐다).
계정은 DB.md 6의 임시 권한처럼 SELECT만 준다. 접속 정보는 모두 이 컨테이너 값이다.

    RUN_MYSQL_TESTS=1 uv run pytest tests/eval/test_courses_mysql.py
"""

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_MYSQL_TESTS") != "1",
    reason="RUN_MYSQL_TESTS=1일 때만 임시 MySQL 컨테이너로 실행",
)

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "test-only"

SCHEMA = """
CREATE TABLE regions (
  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, parent_id BIGINT NULL,
  ldong_regn_cd VARCHAR(5) NOT NULL, ldong_signgu_cd VARCHAR(3) NOT NULL,
  name VARCHAR(50) NOT NULL, short_name VARCHAR(20) NOT NULL,
  depth TINYINT NOT NULL, sort_order INT NOT NULL,
  UNIQUE KEY (ldong_regn_cd, ldong_signgu_cd));
CREATE TABLE tour_classifications (
  code VARCHAR(10) NOT NULL PRIMARY KEY, depth TINYINT NOT NULL,
  parent_code VARCHAR(10) NULL, name VARCHAR(50) NOT NULL, io_type VARCHAR(10) NULL);
CREATE TABLE contents (
  id BIGINT NOT NULL PRIMARY KEY, content_type VARCHAR(20) NOT NULL,
  tour_content_type_id INT NOT NULL, name VARCHAR(200) NOT NULL, address VARCHAR(255),
  latitude DECIMAL(10,7) NOT NULL, longitude DECIMAL(10,7) NOT NULL,
  sido_region_id BIGINT, region_id BIGINT,
  lcls1 VARCHAR(5), lcls2 VARCHAR(6), lcls3 VARCHAR(10), category_id BIGINT,
  io_type VARCHAR(10), thumbnail_url VARCHAR(500), tel VARCHAR(100),
  event_start_date DATE, event_end_date DATE, event_start_time TIME(6),
  event_end_time TIME(6), event_place VARCHAR(255), playtime_raw VARCHAR(500),
  open_time TIME(6), close_time TIME(6), last_entry_time TIME(6),
  operating_hours_raw VARCHAR(500), rest_days VARCHAR(30), rest_date_raw VARCHAR(500),
  pet_allowed TINYINT(1), intro_fetched_at DATETIME(6), popularity_score INT NOT NULL,
  wish_count INT NOT NULL, tour_modified_at DATETIME(6), is_deleted TINYINT(1) NOT NULL,
  created_at DATETIME(6), updated_at DATETIME(6));
CREATE TABLE content_details (
  content_id BIGINT NOT NULL PRIMARY KEY, overview TEXT, homepage VARCHAR(500),
  fee VARCHAR(500), contact VARCHAR(100), host VARCHAR(255), age_limit VARCHAR(100),
  event_program TEXT, fetched_at DATETIME(6));
"""


def _content(
    content_id: int,
    sido: int,
    region: int,
    *,
    kind: str = "ATTRACTION",
    deleted: int = 0,
    event: str = "NULL, NULL, NULL, NULL",
) -> str:
    rest = ("'NONE'", "'MON'", "NULL", "'MON,TUE'")[content_id % 4]
    hours = "NULL, NULL" if content_id % 5 == 0 else "'09:00', '18:00'"
    io = ("'INDOOR'", "'OUTDOOR'", "NULL")[content_id % 3]
    lat = 37.57 + (content_id % 30) * 0.002
    lng = 126.97 + (content_id % 7) * 0.003
    return (
        "INSERT INTO contents (id, content_type, tour_content_type_id, name, latitude, longitude, "
        "sido_region_id, region_id, lcls3, io_type, open_time, close_time, rest_days, "
        "event_start_date, event_end_date, event_start_time, event_end_time, "
        "popularity_score, wish_count, is_deleted) VALUES "
        f"({content_id}, '{kind}', 12, '장소{content_id}', {lat}, {lng}, {sido}, {region}, "
        f"'VE070100', {io}, {hours}, {rest}, {event}, {content_id * 7 % 50 * 20}, 0, {deleted});"
    )


def _data() -> str:
    rows = [
        "INSERT INTO regions VALUES (1, NULL, '11', '', '서울특별시', '서울', 1, 1), "
        "(11, 1, '11', '110', '종로구', '종로구', 2, 1), "
        "(12, 1, '11', '140', '중구', '중구', 2, 2), "
        "(2, NULL, '36110', '', '세종특별자치시', '세종', 1, 2);",
        "INSERT INTO tour_classifications VALUES ('VE070100', 3, 'VE07', '박물관', 'INDOOR');",
    ]
    rows += [_content(i, 1, 11) for i in range(1000, 1060)]
    rows += [_content(i, 1, 12) for i in range(2000, 2030)]
    # 장소가 적은 지역
    rows += [_content(i, 2, 2) for i in range(3001, 3004)]
    # 조건에서 빠지는 것: 삭제, 음식점
    rows += [_content(4001, 1, 11, deleted=1), _content(4002, 1, 11, kind="RESTAURANT")]
    event = "'2026-12-01', '2027-02-28', '11:00', '19:00'"
    rows.append(_content(5001, 1, 11, kind="FESTIVAL", event=event))
    return "\n".join(rows)


def _docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _mysql(name: str, sql: str) -> None:
    subprocess.run(
        ["docker", "exec", "-i", name, "mysql", "-uroot", f"-p{PASSWORD}",
         "--default-character-set=utf8mb4", "jkymhs"],
        input=sql, text=True, check=True, capture_output=True,
    )  # fmt: skip


@pytest.fixture(scope="module")
def database() -> Iterator[int]:
    """임시 MySQL을 띄우고 포트(docker가 고른 값)를 돌려준다."""
    name = f"eval-courses-test-{uuid.uuid4().hex[:8]}"
    _docker(
        "run", "-d", "--rm", "--name", name,
        "-e", f"MYSQL_ROOT_PASSWORD={PASSWORD}", "-e", "MYSQL_DATABASE=jkymhs",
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
        _mysql(name, SCHEMA + _data())
        _mysql(
            name,
            f"CREATE USER 'reader'@'%' IDENTIFIED BY '{PASSWORD}';"
            "GRANT SELECT ON jkymhs.* TO 'reader'@'%';",
        )
        yield port
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def _run(port: int, *args: str, user: str = "reader") -> subprocess.CompletedProcess[str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("AI_DB_", "JKYMHS_DB_", "ANTHROPIC_"))
    }
    env |= {
        "AI_DB_HOST": "127.0.0.1",
        "AI_DB_PORT": str(port),
        "AI_DB_USER": user,
        "AI_DB_PASSWORD": PASSWORD,
        "ANTHROPIC_API_KEY": "",
    }
    done = subprocess.run(
        [sys.executable, "-m", "app.eval.courses", *args],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )  # fmt: skip
    print(done.stdout, done.stderr)
    return done


def test_dry_run(database: int) -> None:
    done = _run(database, "--requests", "20", "--dry-run")
    assert done.returncode == 0, done.stderr
    out = done.stdout
    # 삭제된 장소와 음식점은 읽지 않는다: 60 + 30 + 3 + 축제 1
    assert "장소 94곳" in out
    assert "| 서울특별시 |" in out
    assert "| 세종특별자치시 |" in out
    assert "| 합계 | 20 |" in out
    assert "AI 미호출" in out
    assert "LLM 호출 없음" in out
    assert _run(database, "--requests", "20", "--dry-run").stdout == out


def test_unreadable_database_exits_with_a_short_message(database: int) -> None:
    done = _run(database, "--requests", "1", "--dry-run", user="nobody")
    assert done.returncode == 1
    assert "jkymhs 콘텐츠 테이블을 읽지 못했습니다" in done.stderr
    assert "Traceback" not in done.stderr
    assert "127.0.0.1" not in done.stderr
    assert "nobody" not in done.stderr
