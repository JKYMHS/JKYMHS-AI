"""`ai` 스키마 연결 (DB.md 1, 6).

설정(`AI_DB_*`)으로 async 엔진과 세션 팩토리를 만든다. 드라이버는 `asyncmy`.
연결 정보는 `URL` 객체로 넘긴다. `URL`의 repr·str은 비밀번호를 `***`로 가리므로
엔진 repr과 로그에 비밀번호가 드러나지 않는다. 연결 문자열을 직접 만들거나 출력하지 않는다.
"""

from sqlalchemy import URL
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.config import Settings

# 마이그레이션이 다룰 수 있는 유일한 DB 이름 (DB.md 1, 6)
AI_SCHEMA = "ai"


class UnsafeMigrationTargetError(RuntimeError):
    """마이그레이션 대상이 `ai` 스키마가 아니다."""


def make_db_url(settings: Settings) -> URL:
    """`ai` 스키마 접속 URL. 기본 DB가 `ai`이므로 `alembic_version`도 `ai`에 생긴다."""
    return URL.create(
        drivername="mysql+asyncmy",
        username=settings.ai_db_user,
        password=settings.ai_db_password.get_secret_value() or None,
        host=settings.ai_db_host,
        port=settings.ai_db_port,
        database=settings.ai_db_name,
        query={"charset": "utf8mb4"},
    )


def create_engine(settings: Settings, *, null_pool: bool = False) -> AsyncEngine:
    """`ai` 스키마용 async 엔진.

    풀 크기는 워커마다 `AI_DB_POOL_SIZE + AI_DB_MAX_OVERFLOW`(기본 4)이다. 워커 2개면 8로,
    AI 계정의 `MAX_USER_CONNECTIONS 10`(DB.md 6) 중 2개를 배치에 남긴다. 꺼내기 전에 연결을
    확인하고(`pool_pre_ping`), `AI_DB_POOL_RECYCLE_SEC`마다 새로 만든다.
    `null_pool=True`는 연결을 재사용하지 않는다(마이그레이션·배치처럼 한 번 쓰고 끝나는 작업).
    """
    url = make_db_url(settings)
    if null_pool:
        return create_async_engine(url, poolclass=NullPool)
    return create_async_engine(
        url,
        pool_size=settings.ai_db_pool_size,
        max_overflow=settings.ai_db_max_overflow,
        pool_pre_ping=settings.ai_db_pool_pre_ping,
        pool_recycle=settings.ai_db_pool_recycle_sec,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def ensure_migration_target(settings: Settings) -> None:
    """마이그레이션 대상 DB가 `ai`인지 확인한다. 아니면 `UnsafeMigrationTargetError`.

    AI 서버는 `jkymhs`에 쓰지 않는다(DB.md 1). 설정을 잘못 넣어 Spring 스키마에
    테이블을 만들거나 지우는 일을 막는다. 오류 메시지에는 DB 이름만 넣는다.
    """
    name = settings.ai_db_name
    if name == settings.jkymhs_db_name:
        raise UnsafeMigrationTargetError(
            f"AI_DB_NAME={name!r}이 JKYMHS_DB_NAME과 같습니다. "
            "Spring 스키마에는 마이그레이션을 실행하지 않습니다."
        )
    if name != AI_SCHEMA:
        raise UnsafeMigrationTargetError(
            f"AI_DB_NAME={name!r}: 마이그레이션은 {AI_SCHEMA!r} 스키마에만 실행합니다."
        )
