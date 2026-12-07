"""마이그레이션이 모델과 같은 DDL을 만드는지 확인한다 (DB 없이, offline SQL).

0001의 CREATE TABLE에 이후 리비전의 ALTER TABLE을 차례로 적용해 모델과 비교한다.

실제 DB에서의 확인은 `alembic upgrade head` 뒤 `alembic check`로 한다(README).
"""

import io
import re
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateIndex, CreateTable

from alembic import command
from app.config import get_settings
from app.db.engine import UnsafeMigrationTargetError
from app.db.models import Base

ROOT = Path(__file__).resolve().parents[2]
DIALECT = mysql.dialect()


def _config(buffer: io.StringIO | None = None) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"), output_buffer=buffer or io.StringIO())
    cfg.attributes["configure_logger"] = False
    return cfg


def _normalize(sql: str) -> list[str]:
    """문장 하나를 공백·끝 쉼표를 뺀 줄 목록으로."""
    lines = (line.strip().rstrip(",").rstrip(";") for line in sql.strip().splitlines())
    return sorted(line for line in lines if line)


@pytest.fixture(scope="module")
def upgrade_sql() -> str:
    buffer = io.StringIO()
    command.upgrade(_config(buffer), "head", sql=True)
    return buffer.getvalue()


def test_single_head_0003() -> None:
    script = ScriptDirectory.from_config(_config())
    assert script.get_heads() == ["0003"]
    assert [r.revision for r in script.walk_revisions()] == ["0003", "0002", "0001"]


def test_creates_tables_in_ai_only(upgrade_sql: str) -> None:
    created = set(re.findall(r"CREATE TABLE (\w+)", upgrade_sql))
    assert created == set(Base.metadata.tables) | {"alembic_version"}
    assert "place_embeddings" not in upgrade_sql
    assert "jkymhs" not in upgrade_sql
    assert "FOREIGN KEY" not in upgrade_sql


def _column_name(line: str) -> str:
    return line.split(" ", 1)[0]


def _column_def(definition: str) -> str:
    # `CHANGE`는 NULL 허용을 `NULL`로 적고 CREATE TABLE은 생략한다. 같은 뜻이므로 맞춘다.
    return definition.removesuffix(" NOT NULL").removesuffix(" NULL") + (
        " NOT NULL" if definition.endswith(" NOT NULL") else ""
    )


def _schema_after(sql: str) -> dict[str, dict[str, str]]:
    """offline SQL의 CREATE TABLE에 ALTER TABLE을 차례로 적용한 결과: 테이블 → 열 → 정의.

    열 순서는 보지 않는다(MySQL은 ADD COLUMN을 끝에 붙인다). 정의만 비교한다.
    """
    tables: dict[str, dict[str, str]] = {}
    for match in re.finditer(r"CREATE TABLE (\w+) \((.*?)\n\)[^\n]*;", sql, re.S):
        columns = tables.setdefault(match.group(1), {})
        for line in _normalize(match.group(2)):
            if not line.startswith(("PRIMARY KEY", "UNIQUE", "KEY", "INDEX")):
                columns[_column_name(line)] = _column_def(line)
    for match in re.finditer(r"^ALTER TABLE (\w+) (.*?);$", sql, re.M):
        columns = tables[match.group(1)]
        action = match.group(2)
        if m := re.fullmatch(r"DROP COLUMN (\w+)", action):
            del columns[m.group(1)]
        elif m := re.fullmatch(r"ADD COLUMN (\w+ .*)", action):
            columns[_column_name(m.group(1))] = _column_def(m.group(1))
        elif m := re.fullmatch(r"CHANGE (\w+) (\w+ .*)", action):
            del columns[m.group(1)]
            columns[_column_name(m.group(2))] = _column_def(m.group(2))
        elif m := re.fullmatch(r"ALTER COLUMN (\w+) DROP DEFAULT", action):
            columns[m.group(1)] = re.sub(r" DEFAULT \S+", "", columns[m.group(1)])
        else:
            pytest.fail(f"해석하지 못한 ALTER: {match.group(0)}")
    return tables


def _model_schema() -> dict[str, dict[str, str]]:
    return {
        table.name: {
            _column_name(line): _column_def(line)
            for line in _normalize(str(CreateTable(table).compile(dialect=DIALECT)))
            if not line.startswith(("CREATE TABLE", "PRIMARY KEY", ")"))
        }
        for table in Base.metadata.sorted_tables
    }


def test_migration_ddl_matches_models(upgrade_sql: str) -> None:
    # 모든 리비전을 적용한 결과가 모델과 같다.
    migrated = _schema_after(upgrade_sql)
    migrated.pop("alembic_version")
    assert migrated == _model_schema()


def test_primary_keys_and_options_unchanged_by_0002(upgrade_sql: str) -> None:
    # 테이블을 만든 리비전의 기본 키가 모델과 같다.
    statements = {
        m.group(1): m.group(0)
        for m in re.finditer(r"CREATE TABLE (\w+) \(.*?\n\)[^\n]*;", upgrade_sql, re.S)
    }
    for table in Base.metadata.sorted_tables:
        expected = str(CreateTable(table).compile(dialect=DIALECT))
        pk = re.search(r"PRIMARY KEY \(.*?\)", expected)
        assert pk is not None
        assert pk.group(0) in statements[table.name], table.name


def test_0002_round_trip_restores_0001() -> None:
    def sql(revision: str, *, downgrade: bool = False) -> str:
        buffer = io.StringIO()
        run = command.downgrade if downgrade else command.upgrade
        run(_config(buffer), revision, sql=True)
        return buffer.getvalue()

    only_0001 = _schema_after(sql("0001"))
    up = sql("0001:0002")
    down = sql("0002:0001", downgrade=True)
    after_round_trip = _schema_after(sql("0001") + up + down)

    assert after_round_trip == only_0001
    # 0002가 바꾸는 테이블은 두 개뿐이다.
    assert set(re.findall(r"ALTER TABLE (\w+)", up)) == {"ai_call_logs", "ai_call_daily_stats"}
    assert "jkymhs" not in up + down
    after_up = _schema_after(sql("0001") + up)
    assert "thoughts_tokens" not in after_up["ai_call_logs"]
    assert "thinking_budget" not in after_up["ai_call_logs"]
    assert after_up["ai_call_logs"]["effort"] == "effort VARCHAR(10)"
    assert after_up["ai_call_daily_stats"]["cache_creation_tokens"] == (
        "cache_creation_tokens BIGINT NOT NULL DEFAULT 0"
    )


def test_0003_adds_and_drops_only_place_categories() -> None:
    up, down = io.StringIO(), io.StringIO()
    command.upgrade(_config(up), "0002:0003", sql=True)
    command.downgrade(_config(down), "0003:0002", sql=True)

    assert re.findall(r"CREATE TABLE (\w+)", up.getvalue()) == ["place_categories"]
    assert re.findall(r"DROP TABLE (\w+)", down.getvalue()) == ["place_categories"]
    assert "ALTER TABLE" not in up.getvalue() + down.getvalue()


def test_migration_indexes_match_models(upgrade_sql: str) -> None:
    actual = {line.strip() for line in re.findall(r"^CREATE INDEX .*?;$", upgrade_sql, re.M)}
    expected = {
        str(CreateIndex(ix).compile(dialect=DIALECT)) + ";"
        for table in Base.metadata.sorted_tables
        for ix in table.indexes
    }
    assert actual == expected


def test_tables_declare_charset_and_collation(upgrade_sql: str) -> None:
    for name in Base.metadata.tables:
        match = re.search(rf"CREATE TABLE {name} \(.*?\n\)([^\n]*);", upgrade_sql, re.S)
        assert match is not None, name
        assert match.group(1) == "CHARSET=utf8mb4 COLLATE utf8mb4_0900_ai_ci", name


def test_refuses_non_ai_target(monkeypatch: pytest.MonkeyPatch) -> None:
    # env.py가 Spring 스키마나 다른 DB에는 SQL을 만들기 전에 멈춘다.
    monkeypatch.setenv("AI_DB_NAME", "jkymhs")
    monkeypatch.setenv("AI_DB_PASSWORD", "db-secret")
    get_settings.cache_clear()
    buffer = io.StringIO()
    try:
        with pytest.raises(UnsafeMigrationTargetError) as excinfo:
            command.upgrade(_config(buffer), "head", sql=True)
    finally:
        get_settings.cache_clear()
    assert "db-secret" not in str(excinfo.value)
    assert "CREATE TABLE" not in buffer.getvalue()


def test_downgrade_drops_everything() -> None:
    buffer = io.StringIO()
    command.downgrade(_config(buffer), "0003:base", sql=True)
    sql = buffer.getvalue()
    dropped = set(re.findall(r"DROP TABLE (\w+)", sql))
    assert dropped == set(Base.metadata.tables)
    # 버전 기록은 지우고 `alembic_version` 테이블은 남긴다(Alembic 기본 동작).
    assert "DELETE FROM alembic_version" in sql
