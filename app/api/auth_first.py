"""`/v1/` 경로는 본문을 읽기 전에 Bearer 인증부터 확인한다 (TRD 3.1, 6).

FastAPI는 깨진 JSON을 의존성(`require_api_key`)보다 먼저 파싱해 422를 낸다.
그러면 키 없는 요청이 401이 아니라 422를 받으므로, 라우터에 닿기 전에 같은 검사를 한다.
라우터의 `require_api_key`는 그대로 둔다(OpenAPI 보안 표시와 이중 확인).
"""

from fastapi import Request
from fastapi.security import HTTPBearer
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.auth import require_api_key
from app.api.errors import ApiError, error_response

_bearer = HTTPBearer(auto_error=False)


class AuthFirstMiddleware:
    """`prefix`로 시작하는 경로의 인증을 본문보다 먼저 확인한다.

    `RequestLoggingMiddleware` 안쪽에 두어야 401도 접근 로그에 남는다.
    """

    def __init__(self, app: ASGIApp, prefix: str = "/v1/") -> None:
        self.app = app
        self.prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith(self.prefix):
            request = Request(scope)
            try:
                await require_api_key(request, await _bearer(request))
            except ApiError as exc:
                response = error_response(exc.status, exc.code, exc.message, exc.headers)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
