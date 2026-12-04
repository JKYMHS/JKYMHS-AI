"""FastAPI 앱. 라우터는 각 작업(T1-3, T1-4 등)에서 붙인다."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from sqlalchemy import text

from app.api.auth import warn_if_api_key_missing
from app.api.auth_first import AuthFirstMiddleware
from app.api.courses import router as courses_router
from app.api.errors import register_error_handlers
from app.api.health import install_health, register_health_check
from app.compose.pipeline import LlmComposer
from app.config import Settings, get_settings
from app.db.engine import create_engine, create_session_factory
from app.llm import ClaudeClient, NullCallRecorder, SqlCallRecorder, get_prompt_loader
from app.logging import RequestLoggingMiddleware, configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    warn_if_api_key_missing(settings)

    # DB는 기록용이다. 계정이 없으면(로컬 개발 등) 기록하지 않는다.
    engine = create_engine(settings) if settings.ai_db_user else None
    sessions = None if engine is None else create_session_factory(engine)
    # 키가 없으면 LLM 없이 가까운 순으로 코스를 만든다 (`app.compose.compose`).
    client: ClaudeClient | None = None
    composer: LlmComposer | None = None
    if settings.anthropic_api_key.get_secret_value():
        recorder = NullCallRecorder() if sessions is None else SqlCallRecorder(sessions)
        client = ClaudeClient(settings, recorder)
        prompt = get_prompt_loader().load_configured("compose", settings)
        composer = LlmComposer(settings, client, prompt, sessions)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if client is not None:
            await client.aclose()
        if engine is not None:
            await engine.dispose()

    docs = settings.docs_enabled
    app = FastAPI(
        title="어디갈래 AI 서버",
        version="0.1.0",
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.composer = composer
    app.state.db_sessions = sessions
    # 미들웨어는 나중에 붙인 것이 바깥이다: 로깅 > 오류 > 인증 먼저 확인 > 라우터.
    # `/v1/`은 본문을 읽기 전에 인증부터 확인한다 (깨진 JSON도 키가 없으면 401).
    app.add_middleware(AuthFirstMiddleware, prefix="/v1/")
    register_error_handlers(app)
    app.add_middleware(RequestLoggingMiddleware)
    install_health(app)
    if engine is not None:

        async def db_ok(_: Request) -> bool:
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            return True

        register_health_check(app, "db", db_ok)
    app.include_router(courses_router)
    return app


app = create_app()
