import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_contracts import CaptureRequested
from stakeout_shared.auth import mint_token
from stakeout_shared.bus import CAPTURE_REQUESTED
from stakeout_shared.capture_switch import set_switch
from stakeout_shared.db import CaptureSession, Stream, User
from stakeout_shared.platforms import ResolvedStream, StreamNotLiveError, resolve
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import (
    CaptureSettings,
    PlatformCaptureSettings,
    ServerCaptureSettings,
    Settings,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

Resolve = Callable[[str], Awaitable[ResolvedStream]]

RELEASED = int(time.time()) - 3600
RELEASED_AT = datetime.fromtimestamp(RELEASED, UTC)
LIVE_VIDEO = {
    "id": "4t4AQ15yj1M",
    "live_status": "is_live",
    "title": "lofi radio",
    "release_timestamp": RELEASED,
}


def fetching(info: dict[str, Any]) -> Resolve:
    return partial(resolve, fetch=lambda url: info)


@pytest.fixture
def make_client(settings: Settings, database: AsyncEngine) -> Callable[..., Any]:
    @asynccontextmanager
    async def make(
        resolver: Resolve | None = None, config: Settings | None = None, **transport: Any
    ) -> AsyncIterator[AsyncClient]:
        assert settings.auth.jwt_secret is not None
        async with database.begin() as conn:
            user = (await conn.execute(insert(User).returning(User.id))).scalar_one()
        token = mint_token(settings.auth.jwt_secret, user, timedelta(minutes=5))
        app = create_app(config or settings, resolve=resolver or fetching(LIVE_VIDEO))
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app, **transport),
                base_url="http://test",
                headers={"Authorization": f"Bearer {token}"},
            ) as client,
        ):
            yield client

    return make


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


async def capture_requests(redis: Any) -> list[tuple[str, CaptureRequested]]:
    return [
        (fields[b"id"].decode(), CaptureRequested.model_validate_json(fields[b"data"]))
        for _, fields in await redis.xrange(CAPTURE_REQUESTED)
    ]


@pytest.fixture
async def client(make_client: Callable[..., Any]) -> AsyncIterator[AsyncClient]:
    async with make_client() as c:
        yield c


async def test_registering_a_live_stream_creates_it(client: AsyncClient) -> None:
    response = await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})

    assert response.status_code == 201
    body = response.json()
    assert uuid.UUID(body["id"]).version == 7
    assert body["stream_id"] == "yt:4t4AQ15yj1M"
    assert body["platform"] == "youtube"
    assert body["url"] == "https://www.youtube.com/watch?v=4t4AQ15yj1M"
    assert body["title"] == "lofi radio"
    assert body["status"] == "live"
    assert body["broadcast_started_at"] == RELEASED_AT.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert body["capture"] == {"state": "none", "capture_id": None, "last_heartbeat_at": None}


async def test_other_url_forms_of_a_registered_stream_return_it(client: AsyncClient) -> None:
    first = await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})
    again = await client.post(
        "/v1/streams", json={"url": "https://m.youtube.com/live/4t4AQ15yj1M?feature=share"}
    )
    by_channel = await client.post(
        "/v1/streams", json={"url": "https://www.youtube.com/@LofiGirl/live"}
    )

    assert first.status_code == 201
    assert again.status_code == by_channel.status_code == 200
    assert again.json()["id"] == by_channel.json()["id"] == first.json()["id"]


async def test_get_returns_a_registered_stream(client: AsyncClient) -> None:
    created = (
        await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})
    ).json()

    response = await client.get(f"/v1/streams/{created['id']}")

    assert response.status_code == 200
    assert response.json() == created


async def test_get_shows_an_open_capture_session(
    client: AsyncClient, database: AsyncEngine
) -> None:
    created = (
        await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})
    ).json()
    heartbeat = datetime.now(UTC) - timedelta(seconds=5)
    async with database.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id="cap-1",
                stream_id=uuid.UUID(created["id"]),
                source="server",
                last_heartbeat_at=heartbeat,
            )
        )

    body = (await client.get(f"/v1/streams/{created['id']}")).json()

    assert body["capture"]["state"] == "capturing"
    assert body["capture"]["capture_id"] == "cap-1"
    assert datetime.fromisoformat(body["capture"]["last_heartbeat_at"]) == heartbeat


async def test_a_stream_that_is_not_live_is_refused(make_client: Callable[..., Any]) -> None:
    async with make_client(fetching({**LIVE_VIDEO, "live_status": "was_live"})) as client:
        response = await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STREAM_NOT_LIVE"
    assert response.json()["error"]["details"] == {"stream_id": "yt:4t4AQ15yj1M"}


async def test_a_channel_that_is_not_live_is_refused(
    make_client: Callable[..., Any], database: AsyncEngine
) -> None:
    def offline(url: str) -> dict[str, Any]:
        raise StreamNotLiveError("The channel is not currently live")

    async with make_client(partial(resolve, fetch=offline)) as client:
        response = await client.post(
            "/v1/streams", json={"url": "https://www.youtube.com/@someone/live"}
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STREAM_NOT_LIVE"
    async with database.connect() as conn:
        assert (await conn.execute(select(Stream))).all() == []


async def test_an_unrecognized_url_is_unsupported(client: AsyncClient) -> None:
    response = await client.post("/v1/streams", json={"url": "https://vimeo.com/123"})

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "STREAM_URL_UNSUPPORTED"
    assert error["message"]
    assert error["details"] == {"url": "https://vimeo.com/123"}


async def test_an_unknown_stream_is_not_found(client: AsyncClient) -> None:
    response = await client.get(f"/v1/streams/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "STREAM_NOT_FOUND"


@pytest.mark.parametrize(
    ("method", "path", "body", "status", "code"),
    [
        ("post", "/v1/streams", {}, 422, "REQUEST_INVALID"),
        ("get", "/v1/streams/not-a-uuid", None, 422, "REQUEST_INVALID"),
        ("get", "/v1/nothing-here", None, 404, "NOT_FOUND"),
        ("delete", "/v1/streams", None, 405, "METHOD_NOT_ALLOWED"),
    ],
)
async def test_framework_errors_use_the_global_error_shape(
    client: AsyncClient, method: str, path: str, body: Any, status: int, code: str
) -> None:
    response = await client.request(method, path, json=body)

    assert response.status_code == status
    assert set(response.json()) == {"error"}
    assert set(response.json()["error"]) == {"code", "message", "details"}
    assert response.json()["error"]["code"] == code


async def test_an_unexpected_failure_uses_the_global_error_shape(
    make_client: Callable[..., Any],
) -> None:
    async def broken(url: str) -> ResolvedStream:
        raise RuntimeError("boom")

    async with make_client(broken, raise_app_exceptions=False) as client:
        response = await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})

    assert response.status_code == 500
    assert response.json() == {
        "error": {"code": "INTERNAL_ERROR", "message": "Something went wrong.", "details": {}}
    }


async def test_a_new_stream_requests_a_capture(client: AsyncClient, redis: Any) -> None:
    await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})

    [(msg_id, request)] = await capture_requests(redis)
    assert msg_id == request.request_id
    assert uuid.UUID(request.request_id).version == 7
    assert request.stream_id == "yt:4t4AQ15yj1M"
    assert request.media_url == "https://www.youtube.com/watch?v=4t4AQ15yj1M"
    assert request.broadcast_started_at == RELEASED_AT


async def test_a_later_resolve_never_replaces_the_stored_broadcast_start(
    make_client: Callable[..., Any], redis: Any
) -> None:
    url = {"url": "https://youtu.be/4t4AQ15yj1M"}
    async with make_client() as client:
        first = (await client.post("/v1/streams", json=url)).json()
    older = {**LIVE_VIDEO, "release_timestamp": int(time.time()) - 13 * 3600}
    async with make_client(fetching(older)) as client:
        again = await client.post("/v1/streams", json=url)

    assert again.json()["broadcast_started_at"] == first["broadcast_started_at"]
    requests = [request for _, request in await capture_requests(redis)]
    assert [r.broadcast_started_at for r in requests] == [RELEASED_AT, RELEASED_AT]


async def test_a_stream_already_capturing_is_not_requested_again(
    client: AsyncClient, database: AsyncEngine, redis: Any
) -> None:
    created = (
        await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})
    ).json()
    async with database.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id="cap-1",
                stream_id=uuid.UUID(created["id"]),
                source="server",
                last_heartbeat_at=datetime.now(UTC),
            )
        )

    again = await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})

    assert again.status_code == 200
    assert len(await capture_requests(redis)) == 1


@pytest.mark.parametrize("status", ["ended", "error", "capture_disabled"])
async def test_a_stopped_stream_that_is_live_again_resumes(
    client: AsyncClient, database: AsyncEngine, redis: Any, status: str
) -> None:
    created = (
        await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})
    ).json()
    async with database.begin() as conn:
        await conn.execute(update(Stream).values(status=status))

    again = await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})

    assert again.status_code == 200
    assert again.json()["id"] == created["id"]
    assert again.json()["status"] == "live"
    requests = await capture_requests(redis)
    assert len(requests) == 2
    assert requests[0][0] != requests[1][0]


async def test_a_platform_switched_off_in_redis_refuses_new_captures(
    client: AsyncClient, database: AsyncEngine, redis: Any
) -> None:
    await set_switch(redis, "youtube", "off")

    response = await client.post("/v1/streams", json={"url": "https://youtu.be/4t4AQ15yj1M"})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "CAPTURE_DISABLED"
    assert response.json()["error"]["details"] == {"platform": "youtube"}
    assert await capture_requests(redis) == []
    async with database.connect() as conn:
        assert (await conn.execute(select(Stream))).all() == []


async def test_the_redis_switch_overrides_the_settings_default(
    settings: Settings, redis: Any, make_client: Callable[..., Any]
) -> None:
    off = CaptureSettings(
        server=ServerCaptureSettings(twitch=PlatformCaptureSettings(enabled=False))
    )
    async with make_client(config=settings.model_copy(update={"capture": off})) as client:
        refused = await client.post("/v1/streams", json={"url": "https://twitch.tv/somebody"})
        await set_switch(redis, "twitch", "on")
        allowed = await client.post("/v1/streams", json={"url": "https://twitch.tv/somebody"})

    assert refused.status_code == 503
    assert allowed.status_code == 201
    assert json.loads((await redis.xrange(CAPTURE_REQUESTED))[0][1][b"data"])["stream_id"] == (
        "twitch:somebody/4t4AQ15yj1M"
    )
