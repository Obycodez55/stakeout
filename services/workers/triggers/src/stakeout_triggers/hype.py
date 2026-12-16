import asyncio
import uuid
from collections import Counter

import structlog
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import Alert, HypePoint
from stakeout_shared.bus import UNDERSTANDING_HYPE, consume
from stakeout_shared.db import ALERT_HYPE, ChatWindow, Follow, Stream
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import HypePoint as HypeRow
from stakeout_shared.platforms import deep_link
from stakeout_shared.settings import BusSettings, Settings, TriggersSettings
from stakeout_triggers import flood
from stakeout_triggers.alerts import alert_message, publish_alert
from stakeout_triggers.cascade import STAGE, StreamNotRegisteredError

GROUP = f"{STAGE}-hype"
TITLE = "Should I tune in?"
TOP_TOKENS = 3

log = structlog.get_logger("stakeout.triggers.hype")


class HypeAlerts:
    def __init__(
        self, engine: AsyncEngine, settings: TriggersSettings, redis: Redis, bus: BusSettings
    ) -> None:
        self.engine = engine
        self.settings = settings
        self.redis = redis
        self.bus = bus

    async def on_point(self, point: HypePoint) -> None:
        if point.score < self.settings.hype_score:
            return
        async with AsyncSession(self.engine) as db:
            stream = await db.scalar(select(Stream).where(Stream.stream_id == point.stream_id))
            if stream is None:
                raise StreamNotRegisteredError(f"stream {point.stream_id!r} has no streams row")
            if not await self._sharp_rise(db, stream.id, point.window_start):
                return
            followers = list(
                await db.scalars(
                    select(Follow.id).where(Follow.stream_id == stream.id, Follow.hype_alerts)
                )
            )
            context = await self._context(db, stream.id, point)
        for follow_id in followers:
            alert = await self._fire(stream, follow_id, point, context)
            if alert is not None:
                await publish_alert(self.redis, self.bus, alert)

    async def _sharp_rise(self, db: AsyncSession, stream: uuid.UUID, window_start: int) -> bool:
        since = window_start - self.settings.hype_quiet_s
        # Warm-up backfills its points all at once, so a shorter history can't show a quiet spell.
        first = await db.scalar(
            select(func.min(HypeRow.window_start)).where(HypeRow.stream_id == stream)
        )
        if first is None or first > since:
            return False
        loudest = await db.scalar(
            select(func.max(HypeRow.score)).where(
                HypeRow.stream_id == stream,
                HypeRow.window_start >= since,
                HypeRow.window_start < window_start,
            )
        )
        return loudest is not None and loudest < self.settings.hype_quiet_score

    async def _context(self, db: AsyncSession, stream: uuid.UUID, point: HypePoint) -> str:
        counts: Counter[str] = Counter()
        for tokens, emotes in await db.execute(
            select(ChatWindow.top_tokens, ChatWindow.top_emotes).where(
                ChatWindow.stream_id == stream,
                ChatWindow.window_start >= point.window_start,
                ChatWindow.window_start < point.window_end,
            )
        ):
            counts.update({t["token"]: t["count"] for t in tokens})
            counts.update({e["emote"]: e["count"] for e in emotes})
        top = ", ".join(token for token, _ in counts.most_common(TOP_TOKENS))
        return f"The hype just jumped. Chat: {top}" if top else "The hype just jumped."

    async def _fire(
        self, stream: Stream, follow_id: uuid.UUID, point: HypePoint, context: str
    ) -> Alert | None:
        async with AsyncSession(self.engine, expire_on_commit=False) as db, db.begin():
            follow = await db.scalar(select(Follow).where(Follow.id == follow_id).with_for_update())
            if follow is None or not follow.hype_alerts:
                return None
            stored = await db.scalar(
                select(AlertRow).where(
                    AlertRow.kind == ALERT_HYPE,
                    AlertRow.user_id == follow.user_id,
                    AlertRow.stream_id == stream.id,
                    AlertRow.hype_window_start == point.window_start,
                )
            )
            if stored is not None:
                return alert_message(stream, stored)
            if not await flood.allows(
                db,
                follow,
                ALERT_HYPE,
                point.window_start,
                cooldown_s=self.settings.hype_cooldown_s,
                settings=self.settings,
            ):
                log.info("hype_alert.suppressed", user_id=str(follow.user_id))
                return None
            statement = insert(AlertRow).values(
                user_id=follow.user_id,
                stream_id=stream.id,
                kind=ALERT_HYPE,
                hype_window_start=point.window_start,
                stream_time=point.window_start,
                title=TITLE,
                context=context,
                deep_link=deep_link(
                    stream.stream_id,
                    stream.origin_stream_id,
                    stream.start_offset,
                    point.window_start,
                    anchored=stream.broadcast_started_at is not None,
                ),
                decision={"stage": "hype", "score": point.score},
                source_created_at=point.created_at,
            )
            alert = await db.scalar(statement.on_conflict_do_nothing().returning(AlertRow))
        return alert_message(stream, alert) if alert is not None else None


async def consume_hype_alerts(
    redis: Redis, handler: HypeAlerts, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await consume(
        redis,
        stage=STAGE,
        stream=UNDERSTANDING_HYPE,
        group=GROUP,
        consumer=consumer,
        model=HypePoint,
        handler=handler.on_point,
        bus=settings.bus,
        stop=stop,
        key=lambda point: point.stream_id,
    )
