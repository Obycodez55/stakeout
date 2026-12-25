import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api import streams
from stakeout_api.app import create_app
from stakeout_shared.auth import mint_token
from stakeout_shared.bus import CAPTURE_REQUESTED
from stakeout_shared.capture_switch import set_switch
from stakeout_shared.db import Follow, Stream, User
from stakeout_shared.platforms import ResolvedStream, StreamNotLiveError, resolve
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

Resolve = Callable[[str], Awaitable[ResolvedStream]]

URL = "https://youtu.be/4t4AQ15yj1M"
LIVE_VIDEO = {"id": "4t4AQ15yj1M", "live_status": "is_live", "title": "lofi radio"}


def fetching(info: dict[str, Any]) -> Resolve:
    return partial(resolve, fetch=lambda url: info)


@pytest.fixture
def make_client(settings: Settings, database: AsyncEngine) -> Callable[..., Any]:
    @asynccontextmanager
    async def make(resolver: Resolve | None = None) -> AsyncIterator[AsyncClient]:
        assert settings.auth.jwt_secret is not None
        async with database.begin() as conn:
            user = (await conn.execute(insert(User).returning(User.id))).scalar_one()
        token = mint_token(settings.auth.jwt_secret, user, timedelta(minutes=5))
        app = create_app(settings, resolve=resolver or fetching(LIVE_VIDEO))
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": f"Bearer {token}"},
            ) as client,
        ):
            yield client

    return make


@pytest.fixture
async def client(make_client: Callable[..., Any]) -> AsyncIterator[AsyncClient]:
    async with make_client() as c:
        yield c


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


async def stored_streams(database: AsyncEngine) -> list[uuid.UUID]:
    async with database.connect() as conn:
        return list((await conn.execute(select(Stream.id))).scalars())


async def test_previewing_a_live_link_describes_it_without_registering_it(
    client: AsyncClient, database: AsyncEngine, redis: Any
) -> None:
    response = await client.post("/v1/streams/preview", json={"url": URL})

    assert response.status_code == 200
    assert response.json() == {
        "stream_id": "yt:4t4AQ15yj1M",
        "platform": "youtube",
        "title": "lofi radio",
        "live": True,
        "capture_enabled": True,
        "stream": None,
    }
    assert await stored_streams(database) == []
    assert await redis.xrange(CAPTURE_REQUESTED) == []


async def test_a_video_that_is_not_live_is_reported(
    make_client: Callable[..., Any],
) -> None:
    async with make_client(fetching({**LIVE_VIDEO, "live_status": "was_live"})) as client:
        response = await client.post("/v1/streams/preview", json={"url": URL})

    assert response.status_code == 200
    assert response.json()["live"] is False
    assert response.json()["title"] == "lofi radio"


@pytest.mark.parametrize(
    ("url", "platform", "stream_id"),
    [
        (URL, "youtube", "yt:4t4AQ15yj1M"),
        ("https://www.youtube.com/@someone/live", "youtube", None),
        ("https://www.twitch.tv/someone", "twitch", None),
    ],
)
async def test_a_link_the_platform_reports_as_offline_is_described_without_metadata(
    make_client: Callable[..., Any], url: str, platform: str, stream_id: str | None
) -> None:
    def offline(url: str) -> dict[str, Any]:
        raise StreamNotLiveError("The channel is not currently live")

    async with make_client(partial(resolve, fetch=offline)) as client:
        response = await client.post("/v1/streams/preview", json={"url": url})

    assert response.status_code == 200
    assert response.json() == {
        "stream_id": stream_id,
        "platform": platform,
        "title": None,
        "live": False,
        "capture_enabled": True,
        "stream": None,
    }


async def test_a_disabled_platform_is_reported_rather_than_refused(
    client: AsyncClient, redis: Any
) -> None:
    await set_switch(redis, "youtube", "off")

    response = await client.post("/v1/streams/preview", json={"url": URL})

    assert response.status_code == 200
    assert response.json()["capture_enabled"] is False
    assert response.json()["title"] == "lofi radio"


async def test_an_unrecognized_url_is_unsupported(client: AsyncClient) -> None:
    response = await client.post("/v1/streams/preview", json={"url": "https://vimeo.com/123"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "STREAM_URL_UNSUPPORTED"
    assert response.json()["error"]["details"] == {"url": "https://vimeo.com/123"}


async def follow(database: AsyncEngine, stream: uuid.UUID, user: uuid.UUID | None = None) -> None:
    async with database.begin() as conn:
        if user is None:
            user = (await conn.execute(insert(User).returning(User.id))).scalar_one()
        await conn.execute(insert(Follow).values(user_id=user, stream_id=stream))


async def test_a_known_stream_reports_its_followers_and_whether_the_caller_follows_it(
    client: AsyncClient, database: AsyncEngine
) -> None:
    registered = (await client.post("/v1/streams", json={"url": URL})).json()
    stream = uuid.UUID(registered["id"])
    await follow(database, stream)
    await follow(database, stream)

    before = (await client.post("/v1/streams/preview", json={"url": URL})).json()
    await client.post("/v1/follows", json={"url": URL})
    after = (await client.post("/v1/streams/preview", json={"url": URL})).json()

    assert before["stream"] == {"id": registered["id"], "followers": 2, "following": False}
    assert after["stream"] == {"id": registered["id"], "followers": 3, "following": True}


async def test_a_known_stream_that_nobody_follows_has_no_followers(client: AsyncClient) -> None:
    registered = (await client.post("/v1/streams", json={"url": URL})).json()

    body = (await client.post("/v1/streams/preview", json={"url": URL})).json()

    assert body["stream"] == {"id": registered["id"], "followers": 0, "following": False}


async def test_a_known_video_is_still_identified_once_it_is_offline(
    make_client: Callable[..., Any],
) -> None:
    def offline(url: str) -> dict[str, Any]:
        raise StreamNotLiveError("This video is private")

    async with make_client() as client:
        registered = (await client.post("/v1/streams", json={"url": URL})).json()
    async with make_client(partial(resolve, fetch=offline)) as client:
        body = (await client.post("/v1/streams/preview", json={"url": URL})).json()

    assert body["live"] is False
    assert body["stream"]["id"] == registered["id"]


async def test_the_31st_preview_in_a_minute_is_refused_without_calling_the_platform(
    make_client: Callable[..., Any], redis: Any
) -> None:
    calls: list[str] = []

    def fetch(url: str) -> dict[str, Any]:
        calls.append(url)
        return LIVE_VIDEO

    async with make_client(partial(resolve, fetch=fetch)) as client:
        unsupported = await client.post("/v1/streams/preview", json={"url": "https://vimeo.com/1"})
        allowed = [
            (await client.post("/v1/streams/preview", json={"url": URL})).status_code
            for _ in range(30)
        ]
        refused = await client.post("/v1/streams/preview", json={"url": URL})
    async with make_client() as other:
        someone_else = await other.post("/v1/streams/preview", json={"url": URL})

    assert unsupported.status_code == 422
    assert allowed == [200] * 30
    assert (refused.status_code, refused.json()["error"]["code"]) == (429, "PREVIEW_LIMIT")
    assert refused.json()["error"]["details"] == {"limit": 30}
    assert len(calls) == 30
    assert someone_else.status_code == 200
    [key] = [k for k in await redis.keys("stakeout:previews:*") if await redis.get(k) == b"31"]
    assert 0 < await redis.ttl(key) <= 60


async def test_previewing_needs_a_token(client: AsyncClient) -> None:
    del client.headers["Authorization"]

    response = await client.post("/v1/streams/preview", json={"url": URL})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


@pytest.mark.parametrize("path", ["/v1/streams/preview", "/v1/follows"])
async def test_a_platform_that_does_not_answer_is_given_up_on(
    make_client: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    async def silent(url: str) -> Any:
        await asyncio.sleep(30)

    monkeypatch.setattr(streams, "RESOLVE_TIMEOUT_SECONDS", 0.1)
    async with make_client(silent) as client, asyncio.timeout(5):
        response = await client.post(path, json={"url": URL})

    assert response.status_code == 504
    assert response.json()["error"]["code"] == "PLATFORM_TIMEOUT"
