import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.auth import mint_token
from stakeout_shared.bus import CAPTURE_REQUESTED
from stakeout_shared.capture_switch import set_switch
from stakeout_shared.db import (
    STREAM_CAPTURE_DISABLED,
    STREAM_ENDED,
    STREAM_ERROR,
    STREAM_LIVE,
    CaptureSession,
    Stream,
    User,
    uuid7,
)
from stakeout_shared.platforms import ResolvedStream, StreamNotLiveError, resolve
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

VIDEO = "4t4AQ15yj1M"
YOUTUBE = f"https://www.youtube.com/watch?v={VIDEO}"
TWITCH = "https://www.twitch.tv/lofigirl"


class Platform:
    """Answers lookups, or fails them the way a blocked server's do."""

    def __init__(self) -> None:
        self.info: dict[str, Any] = {"id": VIDEO, "live_status": "is_live", "title": "lofi radio"}
        self.blocked = False
        self.lookups = 0

    async def resolve(self, url: str) -> ResolvedStream:
        def fetch(_: str) -> dict[str, Any]:
            self.lookups += 1
            if self.blocked:
                raise StreamNotLiveError("HTTP Error 403")
            return self.info

        return await resolve(url, fetch=fetch)


@pytest.fixture
def platform() -> Platform:
    return Platform()


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


Follower = Callable[..., Any]


@pytest.fixture
def follower(settings: Settings, database: AsyncEngine, platform: Platform) -> Follower:
    """A client signed in as a new user."""

    @asynccontextmanager
    async def make(
        lookup: Callable[[str], Awaitable[ResolvedStream]] = platform.resolve,
    ) -> AsyncIterator[AsyncClient]:
        async with database.begin() as conn:
            user = (await conn.execute(insert(User).returning(User.id))).scalar_one()
        assert settings.auth.jwt_secret is not None
        token = mint_token(settings.auth.jwt_secret, user, timedelta(minutes=5))
        app = create_app(settings, resolve=lookup)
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


async def follow(follower: Follower, url: str, capture: str | None = "browser") -> Any:
    body = {"url": url} if capture is None else {"url": url, "capture": capture}
    async with follower() as client:
        return await client.post("/v1/follows", json=body)


async def watching(database: AsyncEngine, stream: str, ended: timedelta | None = None) -> None:
    """A capture session of the stream: open and beating, or ended that long ago."""
    now = datetime.now(UTC)
    async with database.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id=str(uuid7()),
                stream_id=uuid.UUID(stream),
                source="server",
                started_at=now - (ended or timedelta()) - timedelta(minutes=1),
                last_heartbeat_at=now - (ended or timedelta()),
                ended_at=None if ended is None else now - ended,
            )
        )


async def known(follower: Follower, database: AsyncEngine, url: str = YOUTUBE) -> str:
    """A live stream another user follows and the server is capturing."""
    response = await follow(follower, url, capture=None)
    assert response.status_code == 201
    stream: str = response.json()["stream"]["id"]
    await watching(database, stream)
    return stream


def error_code(response: Any) -> str:
    code: str = response.json()["error"]["code"]
    return code


async def test_a_known_live_stream_is_joined_without_asking_the_platform(
    follower: Follower, database: AsyncEngine, platform: Platform, redis: Any
) -> None:
    stream = await known(follower, database)
    platform.blocked, platform.lookups = True, 0
    await redis.delete(CAPTURE_REQUESTED)

    response = await follow(follower, f"https://youtu.be/{VIDEO}")

    assert response.status_code == 201
    assert response.json()["stream"]["id"] == stream
    assert platform.lookups == 0
    assert await redis.xrange(CAPTURE_REQUESTED) == []


async def test_without_capture_a_known_stream_is_still_looked_up(
    follower: Follower, database: AsyncEngine, platform: Platform
) -> None:
    await known(follower, database)
    platform.blocked = True

    response = await follow(follower, YOUTUBE, capture=None)

    assert (response.status_code, error_code(response)) == (409, "STREAM_NOT_LIVE")


async def test_a_known_twitch_stream_is_found_by_its_channel(
    follower: Follower, database: AsyncEngine, platform: Platform
) -> None:
    platform.info = {"id": "318809295715", "live_status": "is_live"}
    stream = await known(follower, database, TWITCH)
    platform.blocked, platform.lookups = True, 0

    response = await follow(follower, "https://m.twitch.tv/LofiGirl")

    assert response.json()["stream"]["id"] == stream
    assert response.json()["stream"]["stream_id"] == "twitch:lofigirl/318809295715"
    assert platform.lookups == 0


async def test_a_new_stream_is_looked_up_and_captured_as_usual(
    follower: Follower, platform: Platform, redis: Any
) -> None:
    response = await follow(follower, YOUTUBE)

    assert response.status_code == 201
    assert platform.lookups == 1
    assert len(await redis.xrange(CAPTURE_REQUESTED)) == 1


@pytest.mark.parametrize("url", [YOUTUBE, TWITCH])
async def test_a_new_stream_that_cannot_be_looked_up_says_so(
    follower: Follower, platform: Platform, url: str
) -> None:
    platform.blocked = True

    response = await follow(follower, url)

    assert (response.status_code, error_code(response)) == (503, "STREAM_UNCHECKABLE")
    assert response.json()["error"]["message"] == "Stakeout can't check this stream right now."


async def test_a_lookup_that_times_out_is_one_that_failed(
    follower: Follower, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang(url: str) -> ResolvedStream:
        await asyncio.sleep(60)
        raise AssertionError

    monkeypatch.setattr("stakeout_api.streams.RESOLVE_TIMEOUT_SECONDS", 0.01)

    async with follower(hang) as client:
        response = await client.post("/v1/follows", json={"url": YOUTUBE, "capture": "browser"})

    assert (response.status_code, error_code(response)) == (503, "STREAM_UNCHECKABLE")


async def set_status(database: AsyncEngine, stream: str, status: str) -> None:
    async with database.begin() as conn:
        await conn.execute(
            update(Stream).where(Stream.id == uuid.UUID(stream)).values(status=status)
        )


@pytest.mark.parametrize("url", [YOUTUBE, TWITCH])
async def test_an_ended_stream_is_not_joined(
    follower: Follower, database: AsyncEngine, platform: Platform, url: str
) -> None:
    stream = await known(follower, database, url)
    await set_status(database, stream, STREAM_ENDED)

    platform.info = {**platform.info, "live_status": "was_live"}
    looked_up = await follow(follower, url)
    platform.blocked = True
    not_looked_up = await follow(follower, url)

    assert (looked_up.status_code, error_code(looked_up)) == (409, "STREAM_NOT_LIVE")
    assert error_code(not_looked_up) == "STREAM_UNCHECKABLE"


@pytest.mark.parametrize("ended", [None, timedelta(hours=1)], ids=["never", "an hour ago"])
async def test_a_stream_left_live_with_nothing_watching_it_is_looked_up_again(
    follower: Follower, database: AsyncEngine, platform: Platform, ended: timedelta | None
) -> None:
    stream = (await follow(follower, TWITCH, capture=None)).json()["stream"]["id"]
    if ended is not None:
        await watching(database, stream, ended=ended)
    platform.blocked = True

    response = await follow(follower, TWITCH)

    assert error_code(response) == "STREAM_UNCHECKABLE"


async def test_a_stream_whose_capture_just_ended_is_still_joined(
    follower: Follower, database: AsyncEngine, platform: Platform
) -> None:
    stream = (await follow(follower, YOUTUBE, capture=None)).json()["stream"]["id"]
    await watching(database, stream, ended=timedelta(seconds=20))
    platform.blocked = True

    response = await follow(follower, YOUTUBE)

    assert response.json()["stream"]["id"] == stream


async def test_an_older_broadcast_of_a_channel_is_not_joined_once_a_newer_one_ended(
    follower: Follower, database: AsyncEngine, platform: Platform
) -> None:
    platform.info = {"id": "1", "live_status": "is_live"}
    await known(follower, database, TWITCH)
    platform.info = {"id": "2", "live_status": "is_live"}
    newer = (await follow(follower, TWITCH, capture=None)).json()["stream"]["id"]
    async with database.begin() as conn:
        await conn.execute(
            update(Stream).where(Stream.id == uuid.UUID(newer)).values(status=STREAM_ENDED)
        )
        statuses = set(await conn.scalars(select(Stream.status)))
    assert statuses == {STREAM_LIVE, STREAM_ENDED}
    platform.blocked = True

    response = await follow(follower, TWITCH)

    assert error_code(response) == "STREAM_UNCHECKABLE"


async def test_the_server_switch_does_not_stop_a_browser_following(
    follower: Follower, settings: Settings, redis: Any
) -> None:
    await set_switch(redis, "youtube", "off")

    server = await follow(follower, YOUTUBE, capture=None)
    browser = await follow(follower, YOUTUBE)

    assert (server.status_code, error_code(server)) == (503, "CAPTURE_DISABLED")
    assert browser.status_code == 201


@pytest.mark.parametrize("url", [YOUTUBE, TWITCH])
@pytest.mark.parametrize("status", [STREAM_CAPTURE_DISABLED, STREAM_ERROR])
async def test_a_stream_the_server_has_just_stopped_capturing_is_joined(
    follower: Follower,
    database: AsyncEngine,
    platform: Platform,
    redis: Any,
    url: str,
    status: str,
) -> None:
    stream = (await follow(follower, url, capture=None)).json()["stream"]["id"]
    await watching(database, stream, ended=timedelta(seconds=20))
    await set_status(database, stream, status)
    await set_switch(redis, "youtube", "off")
    await set_switch(redis, "twitch", "off")
    platform.blocked, platform.lookups = True, 0

    async with follower() as client:
        response = await client.post("/v1/follows", json={"url": url, "capture": "browser"})
        shown = await client.get(f"/v1/streams/{stream}")

    assert response.status_code == 201
    assert platform.lookups == 0
    followed = response.json()["stream"]
    assert (followed["id"], followed["status"]) == (stream, status)
    assert (shown.json()["status"], shown.json()["capture"]["state"]) == (status, "none")


@pytest.mark.parametrize("status", [STREAM_LIVE, STREAM_CAPTURE_DISABLED, STREAM_ERROR])
async def test_a_youtube_stream_of_any_age_is_joined_when_the_lookup_fails(
    follower: Follower, database: AsyncEngine, platform: Platform, status: str
) -> None:
    stream = (await follow(follower, YOUTUBE, capture=None)).json()["stream"]["id"]
    await watching(database, stream, ended=timedelta(hours=3))
    await set_status(database, stream, status)
    platform.blocked, platform.lookups = True, 0

    response = await follow(follower, YOUTUBE)

    assert response.status_code == 201
    assert response.json()["stream"]["id"] == stream
    assert response.json()["stream"]["status"] == status
    assert platform.lookups == 1


async def test_an_old_youtube_stream_is_captured_again_when_the_lookup_works(
    follower: Follower, database: AsyncEngine, platform: Platform, redis: Any
) -> None:
    stream = (await follow(follower, YOUTUBE, capture=None)).json()["stream"]["id"]
    await watching(database, stream, ended=timedelta(hours=3))
    await set_status(database, stream, STREAM_ERROR)
    await redis.delete(CAPTURE_REQUESTED)
    platform.lookups = 0

    response = await follow(follower, YOUTUBE)

    assert response.json()["stream"]["status"] == STREAM_LIVE
    assert platform.lookups == 1
    assert len(await redis.xrange(CAPTURE_REQUESTED)) == 1


async def test_an_old_youtube_stream_is_joined_when_the_lookup_times_out(
    follower: Follower, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = (await follow(follower, YOUTUBE, capture=None)).json()["stream"]["id"]

    async def hang(url: str) -> ResolvedStream:
        await asyncio.sleep(60)
        raise AssertionError

    monkeypatch.setattr("stakeout_api.streams.RESOLVE_TIMEOUT_SECONDS", 0.01)

    async with follower(hang) as client:
        response = await client.post("/v1/follows", json={"url": YOUTUBE, "capture": "browser"})

    assert response.json()["stream"]["id"] == stream


@pytest.mark.parametrize("status", [STREAM_CAPTURE_DISABLED, STREAM_ERROR])
async def test_an_old_twitch_stream_is_not_joined(
    follower: Follower, database: AsyncEngine, platform: Platform, status: str
) -> None:
    stream = (await follow(follower, TWITCH, capture=None)).json()["stream"]["id"]
    await watching(database, stream, ended=timedelta(hours=1))
    await set_status(database, stream, status)
    platform.blocked = True

    response = await follow(follower, TWITCH)

    assert error_code(response) == "STREAM_UNCHECKABLE"
