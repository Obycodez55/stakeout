import uuid
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import Alert, TranscriptChunk
from stakeout_shared.bus import ALERTS, publish
from stakeout_shared.db import (
    ALERT_TRIGGER,
    STREAM_ENDED,
    TRIGGER_ACTIVE,
    TRIGGER_DELETED,
    TRIGGER_DRAFT,
    TRIGGER_EXPIRED,
    TRIGGER_FIRED,
    TRIGGER_REPEATING,
    Stream,
    Trigger,
)
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.platforms import deep_link
from stakeout_shared.settings import BusSettings, TriggersSettings
from stakeout_triggers import flood
from stakeout_triggers.context import load_alerted, unseen

_FINAL = (TRIGGER_EXPIRED, TRIGGER_DELETED)

log = structlog.get_logger("stakeout.triggers.alerts")


def mark_fired(trigger: Trigger, stream_time: float) -> None:
    if trigger.kind != TRIGGER_REPEATING:
        trigger.status = TRIGGER_FIRED
    last = trigger.last_fired_stream_time
    trigger.last_fired_stream_time = stream_time if last is None else max(last, stream_time)


async def fire(
    engine: AsyncEngine,
    stream: Stream,
    chunk: TranscriptChunk,
    trigger_id: uuid.UUID,
    *,
    settings: TriggersSettings,
    stage: str,
    confidence: float,
    headline: str | None,
    quote: str,
    seen: Collection[str] | None = None,
) -> Alert | None:
    async with AsyncSession(engine, expire_on_commit=False) as db, db.begin():
        # Triggers of one person share a limit. Keyed by stream because an account merge can change
        # the person, and taken before any row lock so it can't deadlock with that merge.
        await db.execute(
            select(
                func.pg_advisory_xact_lock(func.hashtextextended(f"trigger-alerts:{stream.id}", 0))
            )
        )
        trigger = await db.scalar(select(Trigger).where(Trigger.id == trigger_id).with_for_update())
        if trigger is None:
            return None
        stored = await db.scalar(
            select(AlertRow).where(
                AlertRow.kind == ALERT_TRIGGER,
                AlertRow.trigger_id == trigger.id,
                AlertRow.capture_id == chunk.capture_id,
                AlertRow.seq == chunk.seq,
            )
        )
        if stored is not None:
            return alert_message(stream, stored)
        if trigger.status != TRIGGER_ACTIVE:
            return None
        # Another worker may have alerted since the models were asked whether this is new.
        if seen is not None:
            at, within = chunk.stream_time_start, settings.double_check_s
            alerted = await load_alerted(db, [trigger.id], at, within)
            if unseen(alerted[trigger.id], seen, at, within):
                log.info("trigger_alert.stale", trigger_id=str(trigger.id))
                return None
        limited = await flood.trigger_alert(db, trigger, chunk.stream_time_start, settings)
        if limited == "drop":
            log.info("trigger_alert.dropped", trigger_id=str(trigger.id))
            return None
        mark_fired(trigger, chunk.stream_time_start)
        return await insert_alert(
            db,
            stream,
            chunk.stream_time_start,
            user_id=trigger.user_id,
            kind=ALERT_TRIGGER,
            trigger_id=trigger.id,
            capture_id=chunk.capture_id,
            seq=chunk.seq,
            title=trigger.compiled["summary"],
            context=headline,
            quote=quote,
            decision={"stage": stage, "confidence": confidence},
            source_created_at=chunk.created_at,
            quiet=limited == "quiet",
        )


async def insert_alert(
    db: AsyncSession, stream: Stream, stream_time: float, **values: Any
) -> Alert | None:
    statement = insert(AlertRow).values(
        stream_id=stream.id,
        stream_time=stream_time,
        deep_link=deep_link(
            stream.stream_id,
            stream.origin_stream_id,
            stream.start_offset,
            stream_time,
            anchored=stream.broadcast_started_at is not None,
        ),
        **values,
    )
    alert = await db.scalar(statement.on_conflict_do_nothing().returning(AlertRow))
    return alert_message(stream, alert) if alert is not None else None


# Transcription trails capture, so a stream has only ended for triggers once no chunk has been
# stored for a grace period.
async def expire_ended(
    engine: AsyncEngine, *, grace_s: float, max_s: float, unchecked: Mapping[str, int]
) -> None:
    """`unchecked` counts what the cascade still has to check, by stream."""
    quiet_since = func.now() - timedelta(seconds=grace_s)
    still_arriving = exists().where(
        TranscriptRow.stream_id == Stream.id, TranscriptRow.created_at > quiet_since
    )
    ended = select(Stream.id).where(
        Stream.status == STREAM_ENDED,
        or_(
            Stream.updated_at <= func.now() - timedelta(seconds=max_s),
            and_(
                Stream.updated_at <= quiet_since,
                ~still_arriving,
                Stream.stream_id.not_in(list(unchecked)),
            ),
        ),
    )
    async with engine.begin() as conn:
        expired = await conn.scalars(
            update(Trigger)
            .where(Trigger.stream_id.in_(ended), Trigger.status.not_in(_FINAL))
            .values(
                status=case(
                    (Trigger.status == TRIGGER_DRAFT, TRIGGER_DELETED), else_=TRIGGER_EXPIRED
                ),
                updated_at=func.now(),
            )
            .returning(Trigger.stream_id)
        )
        streams = await conn.scalars(select(Stream.stream_id).where(Stream.id.in_(set(expired))))
        for stream_id in streams:
            if stream_id in unchecked:
                log.warning(
                    "triggers.expired_unchecked",
                    stream_id=stream_id,
                    unchecked=unchecked[stream_id],
                )


def alert_message(stream: Stream, alert: AlertRow) -> Alert:
    created_at: datetime = alert.created_at
    return Alert(
        alert_id=str(alert.id),
        user_id=str(alert.user_id),
        stream_id=stream.stream_id,
        kind=alert.kind,
        stream_time=alert.stream_time,
        created_at=created_at,
        quiet=alert.quiet,
    )


async def publish_alert(redis: Redis, bus: BusSettings, alert: Alert) -> None:
    await publish(redis, ALERTS, "Alert", alert.alert_id, alert, bus)
