import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.auth import mint_token
from stakeout_shared.db import upsert_email_user, upsert_telegram_user
from stakeout_shared.settings import ApiSettings, Settings

pytestmark = pytest.mark.integration

WEB = "http://localhost:3000"


@pytest.fixture
def make_client(settings: Settings, database: AsyncEngine) -> Callable[..., Any]:
    @asynccontextmanager
    async def make(config: Settings | None = None) -> AsyncIterator[AsyncClient]:
        app = create_app(config or settings)
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c,
        ):
            yield c

    return make


@pytest.fixture
async def client(make_client: Callable[..., Any]) -> AsyncIterator[AsyncClient]:
    async with make_client() as c:
        yield c


def bearer(settings: Settings, user: uuid.UUID) -> dict[str, str]:
    assert settings.auth.jwt_secret is not None
    token = mint_token(settings.auth.jwt_secret, user, timedelta(minutes=5))
    return {"Authorization": f"Bearer {token}"}


async def test_me_shows_a_web_user(
    client: AsyncClient, settings: Settings, database: AsyncEngine
) -> None:
    user, _ = await upsert_email_user(database, "viewer@example.com", None)

    response = await client.get("/v1/me", headers=bearer(settings, user))

    assert response.json() == {
        "id": str(user),
        "email": "viewer@example.com",
        "telegram_connected": False,
    }


async def test_me_shows_a_telegram_user(
    client: AsyncClient, settings: Settings, database: AsyncEngine
) -> None:
    user = await upsert_telegram_user(database, 7, 7)

    response = await client.get("/v1/me", headers=bearer(settings, user))

    assert response.json() == {"id": str(user), "email": None, "telegram_connected": True}


@pytest.mark.parametrize("suffix", ["", "/timeline", "/hype"])
async def test_stream_reads_need_a_token(client: AsyncClient, suffix: str) -> None:
    response = await client.get(f"/v1/streams/{uuid.uuid4()}{suffix}")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


async def preflight(client: AsyncClient, origin: str, method: str = "GET") -> Response:
    return await client.options(
        "/v1/me",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": "authorization,last-event-id,content-type",
        },
    )


async def test_the_web_origin_is_allowed_without_cookies(client: AsyncClient) -> None:
    response = await preflight(client, WEB, "PATCH")

    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == WEB
    allowed = response.headers["Access-Control-Allow-Headers"].lower()
    assert "authorization" in allowed
    assert "last-event-id" in allowed
    assert "Access-Control-Allow-Credentials" not in response.headers


async def test_an_error_response_carries_the_cors_header(client: AsyncClient) -> None:
    response = await client.get("/v1/me", headers={"Origin": WEB})

    assert response.status_code == 401
    assert response.headers["Access-Control-Allow-Origin"] == WEB


async def test_another_origin_is_not_allowed(client: AsyncClient) -> None:
    response = await preflight(client, "https://evil.example")

    assert "Access-Control-Allow-Origin" not in response.headers


async def test_the_allowed_origins_are_configurable(
    make_client: Callable[..., Any], settings: Settings
) -> None:
    config = settings.model_copy(
        update={"api": ApiSettings(cors_origins="https://a.example, https://b.example")}
    )

    async with make_client(config) as client:
        for origin in ("https://a.example", "https://b.example"):
            response = await preflight(client, origin)
            assert response.headers["Access-Control-Allow-Origin"] == origin
        assert "Access-Control-Allow-Origin" not in (await preflight(client, WEB)).headers
