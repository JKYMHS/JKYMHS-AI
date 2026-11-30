"""FastAPI 앱. 라우터는 각 작업(T1-3, T1-4 등)에서 붙인다."""

from fastapi import FastAPI

from app.api.auth import warn_if_api_key_missing
from app.api.auth_first import AuthFirstMiddleware
from app.api.courses import router as courses_router
from app.api.errors import register_error_handlers
from app.api.health import install_health
from app.config import Settings, get_settings
from app.logging import RequestLoggingMiddleware, configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    warn_if_api_key_missing(settings)

    docs = settings.docs_enabled
    app = FastAPI(
        title="어디갈래 AI 서버",
        version="0.1.0",
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.settings = settings
    # 미들웨어는 나중에 붙인 것이 바깥이다: 로깅 > 오류 > 인증 먼저 확인 > 라우터.
    # `/v1/`은 본문을 읽기 전에 인증부터 확인한다 (깨진 JSON도 키가 없으면 401).
    app.add_middleware(AuthFirstMiddleware, prefix="/v1/")
    register_error_handlers(app)
    app.add_middleware(RequestLoggingMiddleware)
    install_health(app)
    app.include_router(courses_router)
    return app


app = create_app()
