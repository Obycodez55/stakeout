import asyncio
import base64
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

import aiohttp
import structlog
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid
from pywebpush import WebPushException, webpush_async
from redis.asyncio import Redis
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from stakeout_contracts import Alert
from stakeout_delivery.worker import DeliveryLog, message_lines, skip_event
from stakeout_shared.bus import ALERTS, consume
from stakeout_shared.db import (
    CHANNEL_PUSH,
    DELIVERY_FAILED,
    DELIVERY_SENDING,
    DELIVERY_SENT,
    DELIVERY_SKIPPED,
    DELIVERY_UNKNOWN,
    PushSubscription,
)
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.settings import Settings

PUSH_GROUP = "delivery-push"
CONCURRENT_USERS = 8
MAX_FAILURES = 5
# A push service we can't reach may be our own network's fault, so it takes longer to give up on.
MAX_UNREACHABLE = 20
# statuses our own request causes: its form, VAPID key, size and rate
OUR_FAULT = (400, 401, 403, 413, 429)
# An alert this old isn't worth showing, so the push service drops it.
TTL_SECONDS = 300
SEND_TIMEOUT_SECONDS = 10.0
# Push services cap a message at 4 KB once encrypted.
MAX_BODY_CHARS = 500
GONE = (404, 410)

log = structlog.get_logger("stakeout.delivery.push")


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def new_vapid_keys() -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    private = key.private_numbers().private_value.to_bytes(32, "big")
    return _base64url(public), _base64url(private)


def _payload(alert: AlertRow, now: datetime, more: int) -> str:
    body = "\n".join(message_lines(alert, now, more))
    return json.dumps(
        {
            "alert_id": str(alert.id),
            "stream_id": str(alert.stream_id),
            "title": alert.title[:MAX_BODY_CHARS],
            "body": body[:MAX_BODY_CHARS],
            "url": alert.deep_link,
        },
        ensure_ascii=False,
    )


class PushDelivery:
    def __init__(
        self,
        engine: AsyncEngine,
        http: aiohttp.ClientSession,
        private_key: str,
        subject: str,
        max_alert_age_s: float,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        timeout_s: float = SEND_TIMEOUT_SECONDS,
    ) -> None:
        self.engine = engine
        self.log = DeliveryLog(engine, CHANNEL_PUSH)
        self.http = http
        self.vapid = Vapid.from_string(private_key)
        self.subject = subject
        self.max_alert_age_s = max_alert_age_s
        self.now = now
        self.timeout_s = timeout_s

    async def on_alert(self, message: Alert) -> None:
        async with AsyncSession(self.engine) as db:
            alert = await db.get(AlertRow, uuid.UUID(message.alert_id))
            if alert is None:
                return
            subscriptions = list(
                await db.scalars(
                    select(PushSubscription)
                    .join(AlertRow, AlertRow.user_id == PushSubscription.user_id)
                    .where(AlertRow.id == alert.id)
                )
            )
        if not subscriptions:
            return
        wanted = await self.log.wanted(alert)
        more = await self.log.quiet_before(alert)
        results = await asyncio.gather(
            *(self._send(alert, subscription, wanted, more) for subscription in subscriptions),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _send(
        self, alert: AlertRow, subscription: PushSubscription, wanted: bool, more: int
    ) -> None:
        target = str(subscription.id)
        now = self.now()
        stale = (now - alert.source_created_at).total_seconds() > self.max_alert_age_s
        skip = alert.quiet or stale or not wanted
        claim = await self.log.claim(
            alert.id, target, DELIVERY_SKIPPED if skip else DELIVERY_SENDING
        )
        if claim is None:
            await self.log.settle_earlier(alert.id, target)
            return
        if skip:
            log.info(skip_event(alert, stale), alert_id=str(alert.id))
            return
        # Only the status or the exception's type is kept: messages can hold the endpoint.
        try:
            async with asyncio.timeout(self.timeout_s):
                await webpush_async(
                    {
                        "endpoint": subscription.endpoint,
                        "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
                    },
                    data=_payload(alert, now, more),
                    vapid_private_key=self.vapid,
                    vapid_claims={"sub": self.subject},
                    ttl=TTL_SECONDS,
                    headers={"Urgency": "high"},
                    aiohttp_session=self.http,
                )
        except WebPushException as exc:
            code = getattr(exc.response, "status", None)
            status = DELIVERY_UNKNOWN if code is not None and code >= 500 else DELIVERY_FAILED
            await self.log.finish(claim, status, f"HTTP {code}")
            if code in GONE:
                await self._forget(subscription.id)
            elif code is not None and code not in OUR_FAULT:
                await self._count(subscription.id, PushSubscription.failure_count, MAX_FAILURES)
        except (aiohttp.ClientConnectionError, TimeoutError) as exc:
            await self.log.finish(claim, DELIVERY_UNKNOWN, type(exc).__name__)
            await self._count(subscription.id, PushSubscription.unreachable_count, MAX_UNREACHABLE)
        except Exception as exc:
            await self.log.finish(claim, DELIVERY_FAILED, type(exc).__name__)
        else:
            await self.log.finish(claim, DELIVERY_SENT)
            async with self.engine.begin() as conn:
                await conn.execute(
                    update(PushSubscription)
                    .where(PushSubscription.id == subscription.id)
                    .values(failure_count=0, unreachable_count=0, last_sent_at=func.now())
                )

    async def _forget(self, subscription_id: uuid.UUID) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                delete(PushSubscription).where(PushSubscription.id == subscription_id)
            )
        log.info("delivery.unsubscribed", subscription_id=str(subscription_id))

    async def _count(
        self, subscription_id: uuid.UUID, counter: InstrumentedAttribute[int], limit: int
    ) -> None:
        async with self.engine.begin() as conn:
            failures = await conn.scalar(
                update(PushSubscription)
                .where(PushSubscription.id == subscription_id)
                .values({counter: counter + 1})
                .returning(counter)
            )
        if failures is not None and failures >= limit:
            await self._forget(subscription_id)


async def consume_push(
    redis: Redis, delivery: PushDelivery, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await consume(
        redis,
        stage=PUSH_GROUP,
        stream=ALERTS,
        group=PUSH_GROUP,
        consumer=consumer,
        model=Alert,
        handler=delivery.on_alert,
        bus=settings.bus,
        stop=stop,
        key=lambda alert: alert.user_id,
        max_in_flight=CONCURRENT_USERS,
    )
