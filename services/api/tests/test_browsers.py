import hashlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.auth import mint_token, verify_token
from stakeout_shared.db import Browser, User
from stakeout_shared.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]


@asynccontextmanager
async def serving(settings: Settings, user: uuid.UUID | None = None) -> AsyncIterator[AsyncClient]:
    app = create_app(settings)
    headers = {}
    if user is not None:
        assert settings.auth.jwt_secret is not None
        token = mint_token(settings.auth.jwt_secret, user, timedelta(minutes=5))
        headers["Authorization"] = f"Bearer {token}"
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client,
    ):
        yield client


async def new_user(database: AsyncEngine) -> uuid.UUID:
    async with database.begin() as conn:
        return (await conn.execute(insert(User).returning(User.id))).scalar_one()


@pytest.fixture
async def user(database: AsyncEngine) -> uuid.UUID:
    return await new_user(database)


@pytest.fixture
async def client(settings: Settings, user: uuid.UUID) -> AsyncIterator[AsyncClient]:
    async with serving(settings, user) as c:
        yield c


async def connect(client: AsyncClient, name: str = "Chrome on macOS") -> dict[str, str]:
    response = await client.post("/v1/browsers", json={"name": name})
    assert response.status_code == 201
    body: dict[str, str] = response.json()
    return body


async def swap(client: AsyncClient, key: str) -> Response:
    # the extension has no token yet, only its key
    return await client.post("/v1/browsers/token", json={"key": key}, headers={"Authorization": ""})


async def names(client: AsyncClient) -> list[str]:
    return [item["name"] for item in (await client.get("/v1/browsers")).json()["items"]]


async def test_a_connected_browser_gets_a_key_that_only_its_hash_is_kept_of(
    client: AsyncClient, database: AsyncEngine
) -> None:
    created = await connect(client)

    assert set(created) == {"id", "key"}
    assert len(created["key"]) == 43  # 32 random bytes in base64url
    async with database.connect() as conn:
        row = (await conn.execute(select(Browser.__table__))).one()
    assert row.key_hash == hashlib.sha256(created["key"].encode()).hexdigest()
    assert created["key"] not in [str(value) for value in row]


async def test_the_key_buys_a_ten_minute_token_for_its_owner(
    client: AsyncClient, settings: Settings, user: uuid.UUID
) -> None:
    created = await connect(client)

    response = await swap(client, created["key"])

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    token = response.json()["token"]
    assert settings.auth.jwt_secret is not None
    assert verify_token(settings.auth.jwt_secret, token) == user
    expires = datetime.fromisoformat(response.json()["expires_at"])
    assert timedelta(minutes=9) < expires - datetime.now(expires.tzinfo) <= timedelta(minutes=10)
    me = await client.get("/v1/me", headers={"Authorization": f"Bearer {token}"})
    assert me.json()["id"] == str(user)


async def test_the_list_shows_when_a_browser_was_last_used(client: AsyncClient) -> None:
    created = await connect(client)
    (before,) = (await client.get("/v1/browsers")).json()["items"]

    await swap(client, created["key"])
    (after,) = (await client.get("/v1/browsers")).json()["items"]

    assert before["id"] == created["id"]
    assert before["last_used_at"] is None
    assert after["last_used_at"] is not None
    assert set(after) == {"id", "name", "created_at", "last_used_at"}


async def test_an_unknown_key_is_refused_without_being_repeated(client: AsyncClient) -> None:
    response = await swap(client, "not-a-key-anyone-was-given")

    assert (response.status_code, response.json()["error"]["code"]) == (401, "UNAUTHENTICATED")
    assert "not-a-key" not in response.text


async def test_a_disconnected_browser_gets_no_more_tokens(client: AsyncClient) -> None:
    kept = await connect(client, "laptop")
    gone = await connect(client, "desktop")

    first = await client.delete(f"/v1/browsers/{gone['id']}")
    again = await client.delete(f"/v1/browsers/{gone['id']}")

    assert (first.status_code, again.status_code) == (204, 204)
    assert await names(client) == ["laptop"]
    assert (await swap(client, gone["key"])).status_code == 401
    assert (await swap(client, kept["key"])).status_code == 200


async def test_another_users_browsers_cant_be_seen_or_disconnected(
    client: AsyncClient, settings: Settings, database: AsyncEngine
) -> None:
    mine = await connect(client)

    async with serving(settings, await new_user(database)) as theirs:
        assert await names(theirs) == []
        assert (await theirs.delete(f"/v1/browsers/{mine['id']}")).status_code == 204

    assert await names(client) == ["Chrome on macOS"]
    assert (await swap(client, mine["key"])).status_code == 200


async def test_the_list_is_newest_first_in_pages(client: AsyncClient) -> None:
    for name in ("one", "two", "three"):
        await connect(client, name)

    first = (await client.get("/v1/browsers", params={"limit": 2})).json()
    rest = (
        await client.get("/v1/browsers", params={"limit": 2, "cursor": first["next_cursor"]})
    ).json()

    assert [item["name"] for item in first["items"]] == ["three", "two"]
    assert [item["name"] for item in rest["items"]] == ["one"]
    assert rest["next_cursor"] is None
    bad = await client.get("/v1/browsers", params={"cursor": "nonsense"})
    assert (bad.status_code, bad.json()["error"]["code"]) == (422, "REQUEST_INVALID")


@pytest.mark.parametrize("name", ["", "   ", "x" * 101])
async def test_a_browser_needs_a_short_name(client: AsyncClient, name: str) -> None:
    response = await client.post("/v1/browsers", json={"name": name})

    assert (response.status_code, response.json()["error"]["code"]) == (422, "REQUEST_INVALID")


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/v1/browsers"), ("GET", "/v1/browsers"), ("DELETE", f"/v1/browsers/{uuid.uuid4()}")],
)
async def test_managing_browsers_needs_a_token(settings: Settings, method: str, path: str) -> None:
    async with serving(settings) as anonymous:
        response = await anonymous.request(method, path, json={"name": "x"})

    assert response.status_code == 401
