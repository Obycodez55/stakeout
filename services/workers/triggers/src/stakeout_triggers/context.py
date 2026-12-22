"""What a stream has already reported, so a retelling isn't taken for the event."""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_shared.db import ALERT_TRIGGER, SUMMARY_MINUTE, Alert, Moment, Summary

MOMENTS_MAX = 30
NOTES_MAX = 3
ALERTED_MAX = 3


@dataclass(frozen=True)
class Said:
    at: float
    text: str


@dataclass(frozen=True)
class Context:
    moments: Sequence[Said] = ()
    notes: Sequence[Said] = ()
    alerted: Mapping[uuid.UUID, Sequence[Said]] = field(default_factory=dict)


async def load_reported(
    db: AsyncSession, stream: uuid.UUID, capture_id: str, before: float
) -> Context:
    moments = await db.execute(
        select(Moment.stream_time_start, Moment.title)
        .where(Moment.stream_id == stream, Moment.stream_time_end <= before)
        .order_by(Moment.stream_time_end.desc(), Moment.id.desc())
        .limit(MOMENTS_MAX)
    )
    notes = await db.execute(
        select(Summary.range_start, Summary.text)
        .where(
            Summary.stream_id == stream,
            Summary.capture_id == capture_id,
            Summary.level == SUMMARY_MINUTE,
            Summary.has_speech,
            Summary.range_end <= before,
        )
        .order_by(Summary.range_start.desc())
        .limit(NOTES_MAX)
    )
    return Context(
        moments=sorted((Said(*row) for row in moments), key=lambda s: s.at),
        notes=sorted((Said(*row) for row in notes), key=lambda s: s.at),
    )


async def load_alerted(
    db: AsyncSession, triggers: Sequence[uuid.UUID], before: float
) -> dict[uuid.UUID, list[Said]]:
    alerted = {}
    for trigger in triggers:
        rows = await db.execute(
            select(Alert.stream_time, Alert.quote)
            .where(
                Alert.kind == ALERT_TRIGGER,
                Alert.trigger_id == trigger,
                Alert.stream_time < before,
            )
            .order_by(Alert.stream_time.desc())
            .limit(ALERTED_MAX)
        )
        alerted[trigger] = [Said(at, quote or "") for at, quote in reversed(rows.all())]
    return alerted
