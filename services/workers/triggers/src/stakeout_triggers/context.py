"""What a stream has already reported, so a retelling isn't taken for the event."""

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_shared.db import ALERT_TRIGGER, SUMMARY_MINUTE, Alert, Moment, Summary

MOMENTS_MAX = 30
NOTES_MAX = 3
ALERTED_MAX = 10
ALERTED_FOR_S = 1800


@dataclass(frozen=True)
class Said:
    at: float
    text: str


@dataclass(frozen=True)
class Alerted:
    id: str
    at: float
    headline: str
    quote: str


@dataclass(frozen=True)
class Context:
    moments: Sequence[Said] = ()
    notes: Sequence[Said] = ()
    alerted: Mapping[uuid.UUID, Sequence[Alerted]] = field(default_factory=dict)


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


# The window reaches ahead because chunks can be handled out of stream-time order.
def recent_alerts(alerts: Iterable[Alerted], at: float, ahead_s: float) -> list[Alerted]:
    nearby = [a for a in alerts if at - ALERTED_FOR_S <= a.at < at + ahead_s]
    return sorted(nearby, key=lambda a: a.at)[-ALERTED_MAX:]


def is_recent(alerts: Iterable[Alerted], at: float, within_s: float) -> bool:
    return any(abs(a.at - at) < within_s for a in alerts)


def unseen(alerts: Iterable[Alerted], seen: Collection[str], at: float, within_s: float) -> bool:
    return is_recent((a for a in alerts if a.id not in seen), at, within_s)


async def load_alerted(
    db: AsyncSession, triggers: Sequence[uuid.UUID], at: float, ahead_s: float
) -> dict[uuid.UUID, list[Alerted]]:
    rows = await db.execute(
        select(Alert.trigger_id, Alert.id, Alert.stream_time, Alert.context, Alert.quote).where(
            Alert.kind == ALERT_TRIGGER,
            Alert.trigger_id.in_(triggers),
            Alert.stream_time >= at - ALERTED_FOR_S,
            Alert.stream_time < at + ahead_s,
        )
    )
    found: dict[uuid.UUID, list[Alerted]] = {trigger: [] for trigger in triggers}
    for trigger, alert, stream_time, headline, quote in rows:
        assert trigger is not None
        found[trigger].append(Alerted(str(alert), stream_time, headline or "", quote or ""))
    return {trigger: recent_alerts(alerts, at, ahead_s) for trigger, alerts in found.items()}
