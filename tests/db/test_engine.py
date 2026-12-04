from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool, QueuePool

from app.config import Settings
from app.db.engine import (
    UnsafeMigrationTargetError,
    create_engine,
    create_session_factory,
    ensure_migration_target,
    make_db_url,
)

MAX_USER_CONNECTIONS = 10  # DB.md 6


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "ai_db_host": "db.local",
        "ai_db_port": 3307,
        "ai_db_user": "ai_server",
        "ai_db_password": "db-secret",
        "ai_db_name": "ai",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _pool(engine: AsyncEngine) -> QueuePool:
    pool = engine.sync_engine.pool
    assert isinstance(pool, QueuePool)
    return pool


def test_url_from_settings() -> None:
    url = make_db_url(_settings())
    assert url.drivername == "mysql+asyncmy"
    assert url.host == "db.local"
    assert url.port == 3307
    assert url.username == "ai_server"
    assert url.password == "db-secret"
    assert url.database == "ai"
    assert url.query["charset"] == "utf8mb4"


def test_password_hidden_in_url_and_engine() -> None:
    url = make_db_url(_settings())
    engine = create_engine(_settings())
    try:
        assert isinstance(engine, AsyncEngine)
        for text in (str(url), repr(url), repr(engine), str(engine.url), repr(engine.url)):
            assert "db-secret" not in text
    finally:
        engine.sync_engine.dispose()


def test_empty_password_omitted() -> None:
    url = make_db_url(Settings(_env_file=None, ai_db_user="u", ai_db_password=""))
    assert url.password is None


def test_session_factory_keeps_objects_after_commit() -> None:
    engine = create_engine(_settings())
    try:
        factory = create_session_factory(engine)
        assert factory.kw["expire_on_commit"] is False
    finally:
        engine.sync_engine.dispose()


def test_default_pool_leaves_room_for_batches() -> None:
    s = _settings()
    assert (s.ai_db_pool_size, s.ai_db_max_overflow) == (3, 1)
    per_worker = s.ai_db_pool_size + s.ai_db_max_overflow
    # API 서버가 다 써도 매일 작업(연결 1개)과 다른 배치가 접속할 수 있어야 한다.
    assert MAX_USER_CONNECTIONS - s.uvicorn_workers * per_worker >= 2


def test_engine_uses_pool_settings() -> None:
    engine = create_engine(
        _settings(
            ai_db_pool_size=4,
            ai_db_max_overflow=1,
            ai_db_pool_pre_ping=False,
            ai_db_pool_recycle_sec=600,
        )
    )
    try:
        pool = _pool(engine)
        assert pool.size() == 4
        assert pool._max_overflow == 1
        assert pool._pre_ping is False
        assert pool._recycle == 600
    finally:
        engine.sync_engine.dispose()


def test_engine_default_pool() -> None:
    engine = create_engine(_settings())
    try:
        pool = _pool(engine)
        assert pool.size() == 3
        assert pool._max_overflow == 1
        assert pool._pre_ping is True
        assert pool._recycle == 3600
    finally:
        engine.sync_engine.dispose()


def test_null_pool_for_migrations() -> None:
    engine = create_engine(_settings(), null_pool=True)
    try:
        assert isinstance(engine.sync_engine.pool, NullPool)
    finally:
        engine.sync_engine.dispose()


def test_pool_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_DB_POOL_SIZE", "2")
    monkeypatch.setenv("AI_DB_MAX_OVERFLOW", "0")
    monkeypatch.setenv("AI_DB_POOL_PRE_PING", "false")
    monkeypatch.setenv("AI_DB_POOL_RECYCLE_SEC", "900")
    s = Settings(_env_file=None)
    assert (s.ai_db_pool_size, s.ai_db_max_overflow) == (2, 0)
    assert s.ai_db_pool_pre_ping is False
    assert s.ai_db_pool_recycle_sec == 900


def test_migration_target_ai_allowed() -> None:
    ensure_migration_target(_settings())


@pytest.mark.parametrize(
    ("db_name", "jkymhs_name"),
    [("jkymhs", "jkymhs"), ("spring", "spring"), ("ai_test", "jkymhs"), ("", "jkymhs")],
)
def test_migration_target_refused(db_name: str, jkymhs_name: str) -> None:
    s = _settings(ai_db_name=db_name, jkymhs_db_name=jkymhs_name)
    with pytest.raises(UnsafeMigrationTargetError) as excinfo:
        ensure_migration_target(s)
    message = str(excinfo.value)
    assert "db-secret" not in message
    assert "ai_server" not in message
