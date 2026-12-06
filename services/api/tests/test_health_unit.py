import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from stakeout_api import health
from stakeout_api.app import create_app
from stakeout_shared.settings import Settings

SECRET_MESSAGE = "db-host.internal:5432 password=hunter2"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database={"url": "postgresql://u:p@localhost/db"},
        redis={"url": "redis://localhost"},
        storage={
            "endpoint": "http://localhost:9000",
            "access_key": "a",
            "secret_key": "b",
            "bucket": "c",
        },
    )


async def _boom(*_: object) -> None:
    raise RuntimeError(SECRET_MESSAGE)


async def _hang(*_: object) -> None:
    await asyncio.sleep(60)


async def _get(settings: Settings) -> tuple[int, str, dict[str, object]]:
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        response = await client.get("/health")
    return response.status_code, response.text, response.json()


async def test_response_never_contains_exception_message(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "_check_postgres", _boom)
    monkeypatch.setattr(health, "_check_redis", _boom)
    monkeypatch.setattr(health, "_check_storage", _boom)
    status, text, body = await _get(settings)
    assert status == 503
    assert "hunter2" not in text
    assert "db-host" not in text
    assert body["checks"] == {
        "postgres": "unreachable",
        "redis": "unreachable",
        "storage": "unreachable",
    }


async def test_timeout_reason(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "CHECK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(health, "_check_postgres", _hang)
    monkeypatch.setattr(health, "_check_redis", _boom)
    monkeypatch.setattr(health, "_check_storage", _boom)
    _, _, body = await _get(settings)
    assert isinstance(body["checks"], dict)
    assert body["checks"]["postgres"] == "timeout"
