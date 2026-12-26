import asyncio
import base64
import json
import os
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
import http_ece
import jwt
import pytest
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from multidict import CIMultiDict
from redis.asyncio import Redis
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import Alert
from stakeout_delivery.cli import main
from stakeout_delivery.push import PUSH_GROUP, PushDelivery, consume_push, new_vapid_keys
from stakeout_delivery.worker import StillSending
from stakeout_shared.bus import ALERTS, publish
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import AlertDelivery, Follow, PushSubscription, Stream, Trigger, User
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
PUBLIC_KEY, PRIVATE_KEY = new_vapid_keys()
SUBJECT = "mailto:dev@example.com"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


@dataclass
class Browser:
    """One subscribed browser and what the fake push service was sent for it."""

    name: str
    private_key: ec.EllipticCurvePrivateKey = field(
        default_factory=lambda: ec.generate_private_key(ec.SECP256R1())
    )
    auth: bytes = field(default_factory=lambda: os.urandom(16))
    received: list[tuple[CIMultiDict[str], bytes]] = field(default_factory=list)
    status: int = 201
    hang: bool = False

    @property
    def keys(self) -> dict[str, str]:
        point = self.private_key.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        )
        return {"p256dh": b64(point), "auth": b64(self.auth)}

    def payloads(self) -> list[dict[str, Any]]:
        return [
            json.loads(
                http_ece.decrypt(
                    body,
                    private_key=self.private_key,
                    auth_secret=self.auth,
                    version="aes128gcm",
                )
            )
            for _, body in self.received
        ]


class PushService:
    def __init__(self) -> None:
        self.browsers: dict[str, Browser] = {}
        self.url = ""
        self.closing = asyncio.Event()

    def browser(self, name: str) -> Browser:
        return self.browsers.setdefault(name, Browser(name))

    def endpoint(self, browser: Browser) -> str:
        return f"{self.url}/send/{browser.name}"

    async def handle(self, request: web.Request) -> web.Response:
        browser = self.browsers[request.match_info["name"]]
        browser.received.append((request.headers.copy(), await request.read()))
        if browser.hang:
            await self.closing.wait()
        return web.Response(status=browser.status)


@pytest.fixture
async def service() -> AsyncIterator[PushService]:
    push = PushService()
    app = web.Application()
    app.router.add_post("/send/{name}", push.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    push.url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    yield push
    push.closing.set()
    await runner.cleanup()


@pytest.fixture
async def delivery(database: AsyncEngine) -> AsyncIterator[PushDelivery]:
    async with aiohttp.ClientSession() as http:
        yield PushDelivery(database, http, PRIVATE_KEY, SUBJECT, 600, now=lambda: NOW)


async def seed(database: AsyncEngine, *, age_s: float = 15, **values: Any) -> Alert:
    async with database.begin() as conn:
        user = (await conn.execute(insert(User).returning(User.id))).scalar_one()
        stream = (
            await conn.execute(
                insert(Stream)
                .values(stream_id=f"yt:{user}", platform="youtube", url="x", status="live")
                .returning(Stream.id)
            )
        ).scalar_one()
        await conn.execute(insert(Follow).values(user_id=user, stream_id=stream))
    return await seed_alert(database, user, stream, age_s=age_s, **values)


async def seed_alert(
    database: AsyncEngine, user: uuid.UUID, stream: uuid.UUID, *, age_s: float = 15, **values: Any
) -> Alert:
    row = {
        "user_id": user,
        "stream_id": stream,
        "kind": "trigger",
        "stream_time": 3733.4,
        "title": "Price announced",
        "context": "They named the price",
        "quote": "it's 499",
        "deep_link": "https://www.youtube.com/watch?v=abc&t=3703s",
        "decision": {},
        "source_created_at": NOW - timedelta(seconds=age_s),
    } | values
    async with database.begin() as conn:
        alert_id = (
            await conn.execute(insert(AlertRow).values(**row).returning(AlertRow.id))
        ).scalar_one()
    return Alert(
        alert_id=str(alert_id),
        user_id=str(user),
        stream_id=f"yt:{user}",
        kind=row["kind"],
        stream_time=row["stream_time"],
        created_at=NOW,
    )


async def another_alert(database: AsyncEngine, alert: Alert, window: int) -> Alert:
    stream = await stream_of(database, alert)
    return await seed_alert(
        database, uuid.UUID(alert.user_id), stream, kind="hype", hype_window_start=window
    )


async def subscribe(
    database: AsyncEngine,
    alert: Alert,
    service: PushService,
    browser: Browser,
    *,
    endpoint: str | None = None,
    **values: Any,
) -> uuid.UUID:
    async with database.begin() as conn:
        statement = insert(PushSubscription).values(
            user_id=uuid.UUID(alert.user_id),
            endpoint=endpoint or service.endpoint(browser),
            **browser.keys | values,
        )
        return (await conn.execute(statement.returning(PushSubscription.id))).scalar_one()


async def subscriptions(database: AsyncEngine) -> list[uuid.UUID]:
    async with database.connect() as conn:
        return list(await conn.scalars(select(PushSubscription.id)))


async def deliveries(database: AsyncEngine) -> dict[str, tuple[str, str, str | None]]:
    async with database.connect() as conn:
        rows = await conn.execute(
            select(
                AlertDelivery.target,
                AlertDelivery.channel,
                AlertDelivery.status,
                AlertDelivery.error,
            )
        )
        return {target: (channel, status, error) for target, channel, status, error in rows}


async def stream_of(database: AsyncEngine, alert: Alert) -> uuid.UUID:
    async with database.connect() as conn:
        stream = await conn.scalar(
            select(AlertRow.stream_id).where(AlertRow.id == uuid.UUID(alert.alert_id))
        )
    assert stream is not None
    return stream


async def test_every_browser_of_the_user_gets_the_alert_once(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database)
    laptop, phone = service.browser("laptop"), service.browser("phone")
    ids = [
        await subscribe(database, alert, service, laptop),
        await subscribe(database, alert, service, phone),
    ]
    someone_else = service.browser("theirs")
    await subscribe(database, await seed(database), service, someone_else)

    await delivery.on_alert(alert)
    await delivery.on_alert(alert)

    stream = str(await stream_of(database, alert))
    for browser in (laptop, phone):
        assert browser.payloads() == [
            {
                "alert_id": alert.alert_id,
                "stream_id": stream,
                "title": "Price announced",
                "body": "They named the price\n“it's 499”\nat 1:02:13 · 15 s ago",
                "url": "https://www.youtube.com/watch?v=abc&t=3703s",
            }
        ]
    assert someone_else.received == []
    assert await deliveries(database) == {str(i): ("push", "sent", None) for i in ids}
    async with database.connect() as conn:
        sent_at = await conn.scalars(
            select(PushSubscription.last_sent_at).where(PushSubscription.id.in_(ids))
        )
        assert all(sent_at)


async def test_the_request_is_short_lived_urgent_and_signed_with_our_key(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database)
    browser = service.browser("laptop")
    await subscribe(database, alert, service, browser)

    await delivery.on_alert(alert)

    [(headers, _)] = browser.received
    assert (headers["TTL"], headers["Urgency"]) == ("300", "high")
    token, _, key = headers["Authorization"].removeprefix("vapid t=").partition(",k=")
    assert key == PUBLIC_KEY
    claims = jwt.decode(
        token,
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(PUBLIC_KEY)),
        algorithms=["ES256"],
        audience=service.url,
    )
    assert claims["sub"] == SUBJECT


async def test_a_long_alert_still_fits_in_one_push(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database, context="é" * 5000, deep_link=None)
    browser = service.browser("laptop")
    await subscribe(database, alert, service, browser)

    await delivery.on_alert(alert)

    [payload] = browser.payloads()
    assert (len(browser.received[0][1]) <= 4096, payload["url"]) == (True, None)


async def test_a_user_with_no_browser_is_left_alone(
    delivery: PushDelivery, database: AsyncEngine
) -> None:
    alert = await seed(database)

    await delivery.on_alert(alert)
    await delivery.on_alert(alert.model_copy(update={"alert_id": str(uuid.uuid4())}))

    assert await deliveries(database) == {}


async def test_a_stale_alert_is_recorded_as_skipped_and_not_sent(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database, age_s=601)
    browser = service.browser("laptop")
    subscription = await subscribe(database, alert, service, browser)

    await delivery.on_alert(alert)
    await delivery.on_alert(alert)

    assert browser.received == []
    assert await deliveries(database) == {str(subscription): ("push", "skipped", None)}


async def test_a_quiet_alert_is_skipped_for_every_browser(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database, quiet=True)
    browsers = [service.browser("laptop"), service.browser("phone")]
    ids = [await subscribe(database, alert, service, browser) for browser in browsers]

    await delivery.on_alert(alert)
    await delivery.on_alert(alert)

    assert [browser.received for browser in browsers] == [[], []]
    assert await deliveries(database) == {str(i): ("push", "skipped", None) for i in ids}


async def test_the_next_push_from_a_trigger_says_how_many_more_are_in_the_app(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    first = await seed(database, kind="hype", hype_window_start=1)
    stream = await stream_of(database, first)
    user = uuid.UUID(first.user_id)
    async with database.begin() as conn:
        trigger = await conn.scalar(
            insert(Trigger)
            .values(
                user_id=user,
                stream_id=stream,
                text="price",
                compiled={},
                compiler_version="1",
                kind="repeating",
                status="active",
            )
            .returning(Trigger.id)
        )
    for number, quiet in ((1, True), (2, True), (3, False)):
        # Ids made in one millisecond don't sort by age, so these are set by hand.
        alert = await seed_alert(
            database,
            user,
            stream,
            id=uuid.UUID(int=(1 << 127) + number),
            trigger_id=trigger,
            quiet=quiet,
        )
    browser = service.browser("laptop")
    await subscribe(database, alert, service, browser)

    await delivery.on_alert(alert)

    [payload] = browser.payloads()
    assert payload["body"].split("\n")[-1] == "at 1:02:13 · 15 s ago · 2 more in the app"


async def test_a_push_channel_that_is_off_is_skipped_for_that_stream_only(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database)
    browser = service.browser("laptop")
    subscription = await subscribe(database, alert, service, browser)
    async with database.begin() as conn:
        await conn.execute(update(Follow).values(push=False, telegram=True))
        other = await conn.scalar(
            insert(Stream)
            .values(stream_id="yt:other", platform="youtube", url="x", status="live")
            .returning(Stream.id)
        )
        await conn.execute(insert(Follow).values(user_id=uuid.UUID(alert.user_id), stream_id=other))
    assert other is not None
    elsewhere = await seed_alert(database, uuid.UUID(alert.user_id), other, title="Elsewhere")

    await delivery.on_alert(alert)
    async with database.begin() as conn:
        await conn.execute(update(Follow).values(push=True))
    await delivery.on_alert(alert)
    await delivery.on_alert(elsewhere)

    assert [p["title"] for p in browser.payloads()] == ["Elsewhere"]
    async with database.connect() as conn:
        rows = await conn.execute(
            select(AlertDelivery.alert_id, AlertDelivery.target, AlertDelivery.status)
        )
        assert sorted((str(a), t, s) for a, t, s in rows) == sorted(
            [
                (alert.alert_id, str(subscription), "skipped"),
                (elsewhere.alert_id, str(subscription), "sent"),
            ]
        )


async def test_an_alert_for_an_unfollowed_stream_is_not_pushed(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database)
    browser = service.browser("laptop")
    subscription = await subscribe(database, alert, service, browser)
    async with database.begin() as conn:
        await conn.execute(delete(Follow))

    await delivery.on_alert(alert)

    assert browser.received == []
    assert await deliveries(database) == {str(subscription): ("push", "skipped", None)}


@pytest.mark.parametrize("status", [404, 410])
async def test_a_gone_subscription_is_deleted(
    delivery: PushDelivery, service: PushService, database: AsyncEngine, status: int
) -> None:
    alert = await seed(database)
    gone, fine = service.browser("gone"), service.browser("fine")
    gone.status = status
    gone_id = await subscribe(database, alert, service, gone)
    fine_id = await subscribe(database, alert, service, fine)

    await delivery.on_alert(alert)

    assert await subscriptions(database) == [fine_id]
    assert (await deliveries(database))[str(gone_id)] == ("push", "failed", f"HTTP {status}")


async def test_five_failures_in_a_row_delete_the_subscription(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database)
    browser = service.browser("flaky")
    subscription = await subscribe(database, alert, service, browser)
    window = 0

    async def send(status: int) -> None:
        nonlocal window
        browser.status, window = status, window + 10
        await delivery.on_alert(await another_alert(database, alert, window))

    for status in [500, 500, 500, 500, 201, 500, 500, 500, 500]:
        await send(status)
    assert await subscriptions(database) == [subscription]

    await send(500)
    assert await subscriptions(database) == []


async def counts(database: AsyncEngine) -> list[tuple[int, int]]:
    async with database.connect() as conn:
        rows = await conn.execute(
            select(PushSubscription.failure_count, PushSubscription.unreachable_count)
        )
        return [(failures, unreachable) for failures, unreachable in rows]


@pytest.mark.parametrize("status", [400, 401, 403, 413, 429])
async def test_a_failure_our_request_caused_is_not_counted(
    delivery: PushDelivery, service: PushService, database: AsyncEngine, status: int
) -> None:
    alert = await seed(database)
    browser = service.browser("laptop")
    browser.status = status
    await subscribe(database, alert, service, browser, failure_count=4)

    await delivery.on_alert(alert)

    assert await counts(database) == [(4, 0)]


async def test_our_own_errors_are_not_counted(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database)
    await subscribe(
        database,
        alert,
        service,
        service.browser("broken"),
        p256dh="not-a-key",
        failure_count=4,
        unreachable_count=19,
    )

    await delivery.on_alert(alert)

    assert await counts(database) == [(4, 19)]


async def test_an_unreachable_endpoint_is_given_up_on_after_twenty_tries(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database)
    subscription = await subscribe(
        database,
        alert,
        service,
        service.browser("gone-dark"),
        endpoint="http://127.0.0.1:1/send",
    )

    for window in range(1, 20):
        await delivery.on_alert(await another_alert(database, alert, window * 10))
    assert await subscriptions(database) == [subscription]
    assert await counts(database) == [(0, 19)]

    await delivery.on_alert(await another_alert(database, alert, 200))
    assert await subscriptions(database) == []


async def test_a_successful_send_resets_both_counts(
    delivery: PushDelivery, service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database)
    browser = service.browser("back")
    await subscribe(database, alert, service, browser, failure_count=4, unreachable_count=19)

    await delivery.on_alert(alert)

    assert await counts(database) == [(0, 0)]


@pytest.mark.parametrize(("status", "outcome"), [(403, "failed"), (503, "unknown")])
async def test_an_errored_push_is_never_repeated(
    delivery: PushDelivery,
    service: PushService,
    database: AsyncEngine,
    status: int,
    outcome: str,
) -> None:
    alert = await seed(database)
    browser = service.browser("laptop")
    browser.status = status
    subscription = await subscribe(database, alert, service, browser)

    await delivery.on_alert(alert)
    await delivery.on_alert(alert)

    assert len(browser.received) == 1
    assert await deliveries(database) == {str(subscription): ("push", outcome, f"HTTP {status}")}


async def test_a_failure_never_records_or_logs_the_endpoint_or_keys(
    delivery: PushDelivery,
    service: PushService,
    database: AsyncEngine,
    capsys: pytest.CaptureFixture[str],
) -> None:
    alert = await seed(database)
    unreachable, broken = service.browser("unreachable"), service.browser("broken")
    secret = "http://127.0.0.1:1/send/secret-capability"
    first = await subscribe(database, alert, service, unreachable, endpoint=secret)
    second = await subscribe(database, alert, service, broken, p256dh="not-a-key")

    await delivery.on_alert(alert)

    rows = await deliveries(database)
    assert rows[str(first)] == ("push", "unknown", "ClientConnectorError")
    assert rows[str(second)][1] == "failed"
    output = capsys.readouterr()
    for text in (output.out, output.err, str(rows)):
        assert "secret-capability" not in text
        assert "not-a-key" not in text
        assert PRIVATE_KEY not in text


async def test_a_push_service_that_never_answers_is_given_up_on(
    service: PushService, database: AsyncEngine
) -> None:
    alert = await seed(database)
    browser = service.browser("slow")
    browser.hang = True
    subscription = await subscribe(database, alert, service, browser)

    async with aiohttp.ClientSession() as http:
        delivery = PushDelivery(
            database, http, PRIVATE_KEY, SUBJECT, 600, now=lambda: NOW, timeout_s=0.2
        )
        await delivery.on_alert(alert)

    assert (await deliveries(database))[str(subscription)] == ("push", "unknown", "TimeoutError")
    assert await counts(database) == [(0, 1)]


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


async def pending(redis: Redis) -> int:
    return int((await redis.xpending(ALERTS, PUSH_GROUP))["pending"])


async def test_a_crash_between_sending_and_sent_never_pushes_twice(
    delivery: PushDelivery,
    service: PushService,
    database: AsyncEngine,
    redis: Redis,
    settings: Settings,
) -> None:
    settings.bus.claim_idle_seconds = 0.1
    settings.bus.max_deliveries = 100
    alert = await seed(database)
    browser = service.browser("laptop")
    subscription = str(await subscribe(database, alert, service, browser))
    await publish(redis, ALERTS, "Alert", alert.alert_id, alert, settings.bus)

    browser.hang = True
    crashed = asyncio.create_task(consume_push(redis, delivery, settings, asyncio.Event(), "one"))
    async with asyncio.timeout(5):
        while not browser.received:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    crashed.cancel()
    await asyncio.gather(crashed, return_exceptions=True)
    assert (await deliveries(database))[subscription][1] == "sending"
    browser.hang = False

    with pytest.raises(StillSending):
        await delivery.on_alert(alert)

    async with database.begin() as conn:
        await conn.execute(
            update(AlertDelivery).values(created_at=datetime.now(UTC) - timedelta(seconds=61))
        )
    stop = asyncio.Event()
    restarted = asyncio.create_task(consume_push(redis, delivery, settings, stop, "two"))
    async with asyncio.timeout(5):
        while await pending(redis):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    stop.set()
    await restarted

    assert len(browser.received) == 1
    assert (await deliveries(database))[subscription][1] == "unknown"


def test_vapid_keys_prints_a_pair_without_needing_any_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["stakeout-delivery", "vapid-keys"])

    main()

    values = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    private = ec.derive_private_key(
        int.from_bytes(unb64(values["PUSH__VAPID_PRIVATE_KEY"])), ec.SECP256R1()
    )
    point = private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    assert values["PUSH__VAPID_PUBLIC_KEY"] == b64(point)
