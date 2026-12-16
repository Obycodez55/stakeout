import asyncio
import uuid

import structlog
from redis.asyncio import Redis
from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import Alert, HypePoint, Moment
from stakeout_shared.bus import UNDERSTANDING_HYPE, UNDERSTANDING_MOMENT, consume
from stakeout_shared.db import (
    ALERT_AUTOMATIC,
    ALERT_TRIGGER,
    TRIGGER_ACTIVE,
    Follow,
    Stream,
    Trigger,
)
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import HypePoint as HypeRow
from stakeout_shared.db import Moment as MomentRow
from stakeout_shared.platforms import deep_link
from stakeout_shared.settings import BusSettings, Settings, TriggersSettings
from stakeout_triggers import flood
from stakeout_triggers.alerts import alert_message, publish_alert
from stakeout_triggers.cascade import STAGE, StreamNotRegisteredError

GROUP = f"{STAGE}-auto"
DECIDED_TTL_S = 86_400

log = structlog.get_logger("stakeout.triggers.auto")


class AutoAlerts:
    def __init__(
        self, engine: AsyncEngine, settings: TriggersSettings, redis: Redis, bus: BusSettings
    ) -> None:
        self.engine = engine
        self.settings = settings
        self.redis = redis
        self.bus = bus

    async def on_moment(self, moment: Moment) -> None:
        await self._decide(moment.stream_id)

    async def on_point(self, point: HypePoint) -> None:
        await self._decide(point.stream_id)

    async def _decide(self, stream_id: str) -> None:
        async with AsyncSession(self.engine) as db:
            stream = await db.scalar(select(Stream).where(Stream.stream_id == stream_id))
            if stream is None:
                raise StreamNotRegisteredError(f"stream {stream_id!r} has no streams row")
            first, latest = (
                await db.execute(
                    select(func.min(HypeRow.window_start), func.max(HypeRow.window_end)).where(
                        HypeRow.stream_id == stream.id
                    )
                )
            ).one()
            if latest is None:
                return
            moments = list(
                await db.scalars(
                    select(MomentRow)
                    .where(
                        MomentRow.stream_id == stream.id,
                        MomentRow.stream_time_start >= first,
                        MomentRow.stream_time_end <= latest,
                        MomentRow.stream_time_end >= latest - self.settings.auto_window_s,
                    )
                    .order_by(MomentRow.stream_time_start, MomentRow.id)
                )
            )
        for moment in moments:
            # Without this, a later message would alert whoever has become eligible since. The
            # alerts table is still what prevents duplicates.
            key = f"stakeout:auto-decided:{moment.id}:{moment.stream_time_end}"
            if await self.redis.exists(key):
                continue
            await self._moment(stream, moment)
            await self.redis.set(key, 1, ex=DECIDED_TTL_S)

    async def _moment(self, stream: Stream, moment: MomentRow) -> None:
        async with AsyncSession(self.engine) as db:
            peak = await db.scalar(
                select(func.max(HypeRow.score)).where(
                    HypeRow.stream_id == stream.id,
                    HypeRow.window_start < moment.stream_time_end,
                    HypeRow.window_end > moment.stream_time_start,
                )
            )
            if peak is None or peak < self.settings.auto_score:
                return
            followers = list(
                await db.scalars(select(Follow.id).where(Follow.stream_id == stream.id, _wants()))
            )
        for follow_id in followers:
            alert = await self._fire(stream, follow_id, moment, peak)
            if alert is not None:
                await publish_alert(self.redis, self.bus, alert)

    async def _fire(
        self, stream: Stream, follow_id: uuid.UUID, moment: MomentRow, peak: int
    ) -> Alert | None:
        async with AsyncSession(self.engine, expire_on_commit=False) as db, db.begin():
            follow = await db.scalar(select(Follow).where(Follow.id == follow_id).with_for_update())
            if follow is None:
                return None
            stored = await db.scalar(
                select(AlertRow).where(
                    AlertRow.kind == ALERT_AUTOMATIC,
                    AlertRow.user_id == follow.user_id,
                    AlertRow.moment_id == moment.id,
                )
            )
            if stored is not None:
                return alert_message(stream, stored)
            # A one-shot trigger is no longer active once it fires, so _wants() lets its owner in.
            if await self._already_told(db, follow, moment):
                return None
            if not await flood.allows(
                db,
                follow,
                ALERT_AUTOMATIC,
                moment.stream_time_start,
                cooldown_s=self.settings.auto_cooldown_s,
                settings=self.settings,
            ):
                log.info("auto_alert.suppressed", user_id=str(follow.user_id))
                return None
            statement = insert(AlertRow).values(
                user_id=follow.user_id,
                stream_id=stream.id,
                kind=ALERT_AUTOMATIC,
                moment_id=moment.id,
                stream_time=moment.stream_time_start,
                title=moment.title,
                context=moment.detail or None,
                quote=next((e["quote"] for e in moment.evidence if e.get("quote")), None),
                deep_link=deep_link(
                    stream.stream_id,
                    stream.origin_stream_id,
                    stream.start_offset,
                    moment.stream_time_start,
                    anchored=stream.broadcast_started_at is not None,
                ),
                decision={"stage": "auto", "peak_hype": peak},
                source_created_at=moment.created_at,
            )
            alert = await db.scalar(statement.on_conflict_do_nothing().returning(AlertRow))
        return alert_message(stream, alert) if alert is not None else None

    async def _already_told(self, db: AsyncSession, follow: Follow, moment: MomentRow) -> bool:
        gap = self.settings.unprompted_gap_s
        found = await db.scalar(
            select(AlertRow.id)
            .where(
                AlertRow.kind == ALERT_TRIGGER,
                AlertRow.user_id == follow.user_id,
                AlertRow.stream_id == follow.stream_id,
                AlertRow.stream_time >= moment.stream_time_start - gap,
                AlertRow.stream_time <= moment.stream_time_end + gap,
            )
            .limit(1)
        )
        return found is not None


def _wants() -> ColumnElement[bool]:
    active = exists().where(
        Trigger.user_id == Follow.user_id,
        Trigger.stream_id == Follow.stream_id,
        Trigger.status == TRIGGER_ACTIVE,
    )
    return or_(Follow.auto_alerts.is_(True), and_(Follow.auto_alerts.is_(None), ~active))


async def consume_auto_alerts(
    redis: Redis, handler: AutoAlerts, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await asyncio.gather(
        consume(
            redis,
            stage=STAGE,
            stream=UNDERSTANDING_MOMENT,
            group=GROUP,
            consumer=consumer,
            model=Moment,
            handler=handler.on_moment,
            bus=settings.bus,
            stop=stop,
            key=lambda moment: moment.stream_id,
        ),
        consume(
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
        ),
    )
