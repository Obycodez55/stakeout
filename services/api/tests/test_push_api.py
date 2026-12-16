import base64
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_shared.auth import mint_token
from stakeout_shared.db import PushSubscription, User
from stakeout_shared.settings import PushSettings, Settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc123"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


KEYS = {"p256dh": b64(b"\x04" + b"k" * 64), "auth": b64(b"a" * 16)}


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


async def subscriptions(database: AsyncEngine) -> list[tuple[Any, ...]]:
    async with database.connect() as conn:
        rows = await conn.execute(
            select(
                PushSubscription.user_id,
                PushSubscription.endpoint,
                PushSubscription.auth,
                PushSubscription.user_agent,
                PushSubscription.failure_count,
            )
        )
        return [tuple(row) for row in rows]


def body(endpoint: str = ENDPOINT, **keys: str) -> dict[str, Any]:
    return {"endpoint": endpoint, "keys": KEYS | keys}


async def test_the_public_key_needs_no_token(settings: Settings) -> None:
    settings.push = PushSettings(vapid_public_key="the-public-key")

    async with serving(settings) as anonymous:
        response = await anonymous.get("/v1/push/key")

    assert (response.status_code, response.json()) == (200, {"key": "the-public-key"})


async def test_the_public_key_says_when_push_isnt_set_up(client: AsyncClient) -> None:
    response = await client.get("/v1/push/key")

    assert (response.status_code, response.json()["error"]["code"]) == (503, "PUSH_NOT_CONFIGURED")


async def test_subscribing_twice_keeps_one_subscription_with_the_latest_keys(
    client: AsyncClient, database: AsyncEngine, user: uuid.UUID
) -> None:
    first = await client.post(
        "/v1/push/subscriptions", json=body(), headers={"User-Agent": "Firefox"}
    )
    newer = b64(b"b" * 16)
    again = await client.post(
        "/v1/push/subscriptions", json=body(auth=newer), headers={"User-Agent": "Firefox"}
    )

    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["id"] == again.json()["id"]
    assert await subscriptions(database) == [(user, ENDPOINT, newer, "Firefox", 0)]


async def test_a_browser_that_changes_account_moves_to_the_new_one(
    client: AsyncClient, settings: Settings, database: AsyncEngine
) -> None:
    await client.post("/v1/push/subscriptions", json=body())
    other = await new_user(database)

    async with serving(settings, other) as theirs:
        await theirs.post("/v1/push/subscriptions", json=body())

    assert [row[0] for row in await subscriptions(database)] == [other]


async def test_unsubscribing_removes_only_your_own_and_can_be_repeated(
    client: AsyncClient, settings: Settings, database: AsyncEngine
) -> None:
    await client.post("/v1/push/subscriptions", json=body())

    async with serving(settings, await new_user(database)) as theirs:
        await theirs.request("DELETE", "/v1/push/subscriptions", json={"endpoint": ENDPOINT})
    assert len(await subscriptions(database)) == 1

    for _ in range(2):
        response = await client.request(
            "DELETE", "/v1/push/subscriptions", json={"endpoint": ENDPOINT}
        )
        assert response.status_code == 204
    assert await subscriptions(database) == []


@pytest.mark.parametrize(
    "payload",
    [
        body("http://fcm.googleapis.com/fcm/send/abc"),
        body("https://"),
        body("not a url"),
        body("https://fcm.googleapis.com/" + "x" * 2000),
        body(p256dh="short"),
        body(p256dh=b64(b"\x02" + b"k" * 64)),
        body(auth=b64(b"a" * 4)),
        body(auth="!!!!"),
    ],
)
async def test_a_subscription_that_could_never_be_sent_to_is_refused(
    client: AsyncClient, database: AsyncEngine, payload: dict[str, Any]
) -> None:
    response = await client.post("/v1/push/subscriptions", json=payload)

    assert (response.status_code, response.json()["error"]["code"]) == (422, "REQUEST_INVALID")
    assert payload["endpoint"] not in response.text
    assert await subscriptions(database) == []


@pytest.mark.parametrize("method", ["POST", "DELETE"])
async def test_subscriptions_need_a_token(settings: Settings, method: str) -> None:
    async with serving(settings) as anonymous:
        response = await anonymous.request(method, "/v1/push/subscriptions", json=body())

    assert response.status_code == 401


async def test_the_dev_page_is_absent_unless_enabled(client: AsyncClient) -> None:
    for path in ("/dev/push", "/dev/push-sw.js"):
        assert (await client.get(path)).status_code == 404


async def test_the_dev_page_serves_a_page_and_its_service_worker(settings: Settings) -> None:
    settings.push = PushSettings(dev_page=True)

    async with serving(settings) as anonymous:
        page = await anonymous.get("/dev/push")
        worker = await anonymous.get("/dev/push-sw.js")

    assert page.headers["content-type"].startswith("text/html")
    assert "/dev/push-sw.js" in page.text and "/v1/push/subscriptions" in page.text
    assert worker.headers["content-type"].startswith("text/javascript")
    assert "notificationclick" in worker.text


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://localhost/send",
        "https://127.0.0.1/send",
        "https://127.1/send",
        "https://10.0.0.8/send",
        "https://169.254.169.254/latest",
        "https://[::1]/send",
        "https://[::ffff:192.168.1.1]/send",
        "https://push.example.com/send",
        "https://fcm.googleapis.com.evil.test/send",
        "https://evilpush.apple.com/send",
        "https://fcm.googleapis.com@127.0.0.1/send",
        "https://127.0.0.1\\@fcm.googleapis.com/send",
    ],
)
async def test_only_a_known_push_service_can_be_subscribed(
    client: AsyncClient, database: AsyncEngine, endpoint: str
) -> None:
    response = await client.post("/v1/push/subscriptions", json=body(endpoint))

    assert (response.status_code, response.json()["error"]["code"]) == (422, "REQUEST_INVALID")
    assert await subscriptions(database) == []


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://web.push.apple.com/abc",
        "https://wns2-par02p.notify.windows.com/w/?token=abc",
    ],
)
async def test_each_browsers_push_service_is_accepted(client: AsyncClient, endpoint: str) -> None:
    response = await client.post("/v1/push/subscriptions", json=body(endpoint))

    assert response.status_code == 201
