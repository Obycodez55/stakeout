import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_contracts import CaptureRequested
from stakeout_shared.auth import mint_token
from stakeout_shared.bus import CAPTURE_REQUESTED
from stakeout_shared.db import Follow, Stream, User
from stakeout_shared.platforms import ResolvedStream, resolve
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

URL = "https://youtu.be/4t4AQ15yj1M"
LIVE_VIDEO = {"id": "4t4AQ15yj1M", "live_status": "is_live", "title": "lofi radio"}


def fetching(info: dict[str, Any]) -> Callable[[str], Awaitable[ResolvedStream]]:
    return partial(resolve, fetch=lambda url: info)


async def capture_requests(redis: Any) -> list[CaptureRequested]:
    return [
        CaptureRequested.model_validate_json(fields[b"data"])
        for _, fields in await redis.xrange(CAPTURE_REQUESTED)
    ]


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
async def user_id(database: AsyncEngine) -> uuid.UUID:
    async with database.begin() as conn:
        return (await conn.execute(insert(User).returning(User.id))).scalar_one()


def bearer(
    settings: Settings, user: uuid.UUID, ttl: timedelta = timedelta(minutes=5)
) -> dict[str, str]:
    assert settings.auth.jwt_secret is not None
    return {"Authorization": f"Bearer {mint_token(settings.auth.jwt_secret, user, ttl)}"}


@pytest.fixture
async def client(settings: Settings, user_id: uuid.UUID) -> AsyncIterator[AsyncClient]:
    app = create_app(settings, resolve=fetching(LIVE_VIDEO))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers=bearer(settings, user_id),
        ) as c,
    ):
        yield c


@pytest.fixture
def anonymous(settings: Settings) -> Callable[..., Any]:
    @asynccontextmanager
    async def make() -> AsyncIterator[AsyncClient]:
        app = create_app(settings, resolve=fetching(LIVE_VIDEO))
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c,
        ):
            yield c

    return make


async def test_an_authenticated_user_can_follow_a_stream(client: AsyncClient) -> None:
    response = await client.post("/v1/follows", json={"url": URL})

    assert response.status_code == 201
    body = response.json()
    assert uuid.UUID(body["id"]).version == 7
    assert body["stream"]["stream_id"] == "yt:4t4AQ15yj1M"
    assert body["stream"]["status"] == "live"
    assert body["auto_alerts"] is None
    assert body["hype_alerts"] is True


async def test_following_registers_the_stream_and_starts_capture(
    client: AsyncClient, redis: Any
) -> None:
    await client.post("/v1/follows", json={"url": URL})

    requests = await capture_requests(redis)
    assert len(requests) == 1
    assert requests[0].stream_id == "yt:4t4AQ15yj1M"


async def test_following_twice_returns_the_same_follow(
    client: AsyncClient, database: AsyncEngine, redis: Any
) -> None:
    first = await client.post("/v1/follows", json={"url": URL})
    again = await client.post("/v1/follows", json={"url": URL})

    assert first.status_code == 201
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    async with database.connect() as conn:
        assert len((await conn.execute(select(Follow))).all()) == 1


async def test_following_a_stream_that_is_not_live_is_refused(
    settings: Settings, user_id: uuid.UUID
) -> None:
    app = create_app(settings, resolve=fetching({**LIVE_VIDEO, "live_status": "not_live"}))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers=bearer(settings, user_id),
        ) as c,
    ):
        response = await c.post("/v1/follows", json={"url": URL})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STREAM_NOT_LIVE"


async def test_the_list_shows_my_follows_only(
    client: AsyncClient, database: AsyncEngine, settings: Settings
) -> None:
    follow = (await client.post("/v1/follows", json={"url": URL})).json()
    async with database.begin() as conn:
        other = (await conn.execute(insert(User).returning(User.id))).scalar_one()
    app = create_app(settings, resolve=fetching(LIVE_VIDEO))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers=bearer(settings, other),
        ) as theirs,
    ):
        await theirs.post("/v1/follows", json={"url": URL})
        theirs_listed = (await theirs.get("/v1/follows")).json()

    mine = (await client.get("/v1/follows")).json()

    assert [i["id"] for i in mine["items"]] == [follow["id"]]
    assert [i["id"] for i in theirs_listed["items"]] != [follow["id"]]
    assert mine["items"][0]["stream"]["title"] == "lofi radio"
    assert mine["items"][0]["stream"]["platform"] == "youtube"


async def test_patch_changes_the_alert_settings(client: AsyncClient) -> None:
    follow = (await client.post("/v1/follows", json={"url": URL})).json()
    stream = follow["stream"]["id"]

    response = await client.patch(
        f"/v1/follows/{stream}", json={"auto_alerts": False, "hype_alerts": False}
    )

    assert response.status_code == 200
    assert response.json()["id"] == follow["id"]
    assert response.json()["auto_alerts"] is False
    assert response.json()["hype_alerts"] is False
    kept = await client.patch(f"/v1/follows/{stream}", json={"hype_alerts": True})
    assert kept.json()["auto_alerts"] is False
    assert kept.json()["hype_alerts"] is True


async def test_patch_can_reset_auto_alerts_to_null(client: AsyncClient) -> None:
    stream = (await client.post("/v1/follows", json={"url": URL})).json()["stream"]["id"]
    await client.patch(f"/v1/follows/{stream}", json={"auto_alerts": True})

    response = await client.patch(f"/v1/follows/{stream}", json={"auto_alerts": None})

    assert response.json()["auto_alerts"] is None


async def test_patch_turns_an_alert_channel_off_for_one_follow(client: AsyncClient) -> None:
    follow = (await client.post("/v1/follows", json={"url": URL})).json()
    stream = follow["stream"]["id"]
    assert (follow["push"], follow["telegram"]) == (True, True)

    response = await client.patch(f"/v1/follows/{stream}", json={"push": False})

    assert (response.json()["push"], response.json()["telegram"]) == (False, True)
    kept = await client.patch(f"/v1/follows/{stream}", json={"telegram": False})
    assert (kept.json()["push"], kept.json()["telegram"]) == (False, False)
    [listed] = (await client.get("/v1/follows")).json()["items"]
    assert (listed["push"], listed["telegram"]) == (False, False)


@pytest.mark.parametrize("channel", ["push", "telegram"])
async def test_a_channel_cannot_be_set_to_null(client: AsyncClient, channel: str) -> None:
    stream = (await client.post("/v1/follows", json={"url": URL})).json()["stream"]["id"]

    response = await client.patch(f"/v1/follows/{stream}", json={channel: None})

    assert response.status_code == 422


async def test_patch_of_a_stream_i_do_not_follow_is_not_found(client: AsyncClient) -> None:
    response = await client.patch(f"/v1/follows/{uuid.uuid4()}", json={"hype_alerts": False})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "FOLLOW_NOT_FOUND"


async def test_delete_unfollows_and_keeps_the_stream(
    client: AsyncClient, database: AsyncEngine
) -> None:
    stream = (await client.post("/v1/follows", json={"url": URL})).json()["stream"]["id"]

    response = await client.delete(f"/v1/follows/{stream}")

    assert response.status_code == 204
    assert (await client.get("/v1/follows")).json()["items"] == []
    async with database.connect() as conn:
        assert len((await conn.execute(select(Stream))).all()) == 1
    again = await client.delete(f"/v1/follows/{stream}")
    assert again.status_code == 404


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/follows"),
        ("GET", "/v1/follows"),
        ("PATCH", f"/v1/follows/{uuid.uuid4()}"),
        ("DELETE", f"/v1/follows/{uuid.uuid4()}"),
        ("POST", "/v1/streams"),
    ],
)
async def test_a_missing_token_is_unauthenticated(
    anonymous: Callable[..., Any], method: str, path: str
) -> None:
    async with anonymous() as c:
        response = await c.request(method, path, json={"url": URL})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


async def test_an_expired_token_is_unauthenticated(
    anonymous: Callable[..., Any], settings: Settings, user_id: uuid.UUID
) -> None:
    headers = bearer(settings, user_id, ttl=timedelta(seconds=-60))
    async with anonymous() as c:
        response = await c.get("/v1/follows", headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


async def test_a_wrong_audience_token_is_unauthenticated(
    anonymous: Callable[..., Any], settings: Settings, user_id: uuid.UUID
) -> None:
    assert settings.auth.jwt_secret is not None
    now = datetime.now(UTC)
    token = jwt.encode(
        {"sub": str(user_id), "iat": now, "exp": now + timedelta(minutes=5), "aud": "other"},
        settings.auth.jwt_secret.get_secret_value(),
        algorithm="HS256",
    )
    async with anonymous() as c:
        response = await c.get("/v1/follows", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


async def test_a_token_for_an_unknown_user_is_unauthenticated(
    anonymous: Callable[..., Any], settings: Settings
) -> None:
    async with anonymous() as c:
        response = await c.get("/v1/follows", headers=bearer(settings, uuid.uuid4()))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"
