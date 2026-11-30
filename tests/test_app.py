import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.main import app, create_app

DOC_PATHS = ("/docs", "/redoc", "/openapi.json")


def test_module_app_exists() -> None:
    assert app.title


async def test_docs_served_when_enabled() -> None:
    application = create_app(Settings(_env_file=None, docs_enabled=True))
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://t") as client:
        responses = {path: await client.get(path) for path in DOC_PATHS}

    assert all(r.status_code == 200 for r in responses.values())
    assert responses["/openapi.json"].json()["info"]["title"] == application.title


async def test_docs_hidden_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOCS_ENABLED", raising=False)
    application = create_app(Settings(_env_file=None))
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://t") as client:
        responses = {path: await client.get(path) for path in DOC_PATHS}

    assert all(r.status_code == 404 for r in responses.values())
