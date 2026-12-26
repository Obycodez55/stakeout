import uuid
from datetime import datetime, timedelta
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import case, exists, func, select, update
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
from stakeout_shared.settings import BusSettings

_FINAL = (TRIGGER_EXPIRED, TRIGGER_DELETED)


def cooling(trigger: Trigger, stream_time: float) -> bool:
    last = trigger.last_fired_stream_time
    return (
        trigger.kind == TRIGGER_REPEATING
        and last is not None
        and stream_time < last + trigger.cooldown_s
    )


def mark_fired(trigger: Trigger, stream_time: float) -> None:
    if trigger.kind != TRIGGER_REPEATING:
        trigger.status = TRIGGER_FIRED
    trigger.last_fired_stream_time = stream_time


async def fire(
    engine: AsyncEngine,
    stream: Stream,
    chunk: TranscriptChunk,
    trigger_id: uuid.UUID,
    *,
    stage: str,
    confidence: float,
    headline: str | None,
    quote: str,
) -> Alert | None:
    async with AsyncSession(engine, expire_on_commit=False) as db, db.begin():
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
        if cooling(trigger, chunk.stream_time_start):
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
async def expire_ended(engine: AsyncEngine, grace_s: float) -> None:
    quiet_since = func.now() - timedelta(seconds=grace_s)
    still_arriving = exists().where(
        TranscriptRow.stream_id == Stream.id, TranscriptRow.created_at > quiet_since
    )
    ended = select(Stream.id).where(
        Stream.status == STREAM_ENDED, Stream.updated_at <= quiet_since, ~still_arriving
    )
    async with engine.begin() as conn:
        await conn.execute(
            update(Trigger)
            .where(Trigger.stream_id.in_(ended), Trigger.status.not_in(_FINAL))
            .values(
                status=case(
                    (Trigger.status == TRIGGER_DRAFT, TRIGGER_DELETED), else_=TRIGGER_EXPIRED
                ),
                updated_at=func.now(),
            )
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
