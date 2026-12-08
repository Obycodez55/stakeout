import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.db import CaptureSession, Stream
from stakeout_shared.platforms import ResolvedStream, StreamNotLiveError, resolve
from stakeout_shared.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

Resolve = Callable[[str], Awaitable[ResolvedStream]]

LIVE_VIDEO = {
    "id": "4t4AQ15yj1M",
    "live_status": "is_live",
    "title": "lofi radio",
    "release_timestamp": 1793728839,
}


def fetching(info: dict[str, Any]) -> Resolve:
    return partial(resolve, fetch=lambda url: info)


@pytest.fixture
def make_client(settings: Settings) -> Callable[..., Any]:
    @asynccontextmanager
    async def make(resolver: Resolve | None = None, **transport: Any) -> AsyncIterator[AsyncClient]:
        app = create_app(settings, resolve=resolver or fetching(LIVE_VIDEO))
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app, **transport), base_url="http://test"
            ) as client,
        ):
            yield client

    return make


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
    assert body["broadcast_started_at"] == "2026-11-03T18:00:39Z"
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
