import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.auth import mint_token
from stakeout_shared.db import TelegramLinkCode, User, upsert_email_user, upsert_telegram_user
from stakeout_shared.settings import Settings, TelegramSettings

pytestmark = pytest.mark.integration


@pytest.fixture
async def client(settings: Settings, database: AsyncEngine) -> AsyncIterator[AsyncClient]:
    telegram = TelegramSettings(bot_username="stakeout_bot")
    app = create_app(settings.model_copy(update={"telegram": telegram}))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c,
    ):
        yield c


@pytest.fixture
async def user(database: AsyncEngine) -> uuid.UUID:
    user_id, _ = await upsert_email_user(database, "viewer@example.com", None)
    return user_id


def bearer(settings: Settings, user: uuid.UUID) -> dict[str, str]:
    assert settings.auth.jwt_secret is not None
    token = mint_token(settings.auth.jwt_secret, user, timedelta(minutes=5))
    return {"Authorization": f"Bearer {token}"}


async def test_link_returns_a_deep_link_and_stores_only_the_codes_hash(
    client: AsyncClient, settings: Settings, database: AsyncEngine, user: uuid.UUID
) -> None:
    response = await client.post("/v1/telegram/link", headers=bearer(settings, user))

    assert response.status_code == 201
    url = urlsplit(response.json()["url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "t.me", "/stakeout_bot")
    [code] = parse_qs(url.query)["start"]
    assert len(code) == 32
    expires_at = datetime.fromisoformat(response.json()["expires_at"])
    assert abs(expires_at - datetime.now(UTC) - timedelta(minutes=10)) < timedelta(minutes=1)
    async with database.connect() as conn:
        [row] = (await conn.execute(select(TelegramLinkCode.__table__))).mappings().all()
    assert row["code_hash"] == hashlib.sha256(code.encode()).hexdigest()
    assert (row["user_id"], row["used_at"]) == (user, None)
    assert code not in str(dict(row))


async def test_link_says_when_telegram_isnt_set_up(
    settings: Settings, database: AsyncEngine, user: uuid.UUID
) -> None:
    app = create_app(settings.model_copy(update={"telegram": TelegramSettings()}))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c,
    ):
        response = await c.post("/v1/telegram/link", headers=bearer(settings, user))

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "TELEGRAM_NOT_CONFIGURED"


@pytest.mark.parametrize(("method", "path"), [("POST", "/link"), ("DELETE", "")])
async def test_telegram_routes_need_a_token(client: AsyncClient, method: str, path: str) -> None:
    response = await client.request(method, f"/v1/telegram{path}")

    assert response.status_code == 401


async def test_disconnect_clears_only_the_callers_telegram(
    client: AsyncClient, settings: Settings, database: AsyncEngine
) -> None:
    mine = await upsert_telegram_user(database, 7, 7)
    theirs = await upsert_telegram_user(database, 8, 8)

    response = await client.delete("/v1/telegram", headers=bearer(settings, mine))
    again = await client.delete("/v1/telegram", headers=bearer(settings, mine))

    assert (response.status_code, again.status_code) == (204, 204)
    async with database.connect() as conn:
        rows = await conn.execute(select(User.id, User.telegram_user_id, User.telegram_chat_id))
        assert {r[0]: (r[1], r[2]) for r in rows} == {mine: (None, None), theirs: (8, 8)}
