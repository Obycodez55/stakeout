"""What a stream has already reported, so a retelling isn't taken for the event."""

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_shared.db import (
    ALERT_TRIGGER,
    SUMMARY_MINUTE,
    Alert,
    HypePoint,
    Moment,
    Summary,
    Trigger,
    TriggerEvaluation,
)
from stakeout_shared.settings import TriggersSettings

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
class History:
    """A trigger's past alerts as one check sees them."""

    alerted: Sequence[Alerted] = ()
    # False only for a mention: its subject coming back alerts even if the models call it the same
    open: bool | None = None
    # too soon after an alert in the same conversation for another
    held: bool = False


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


def shows_subject(d: Mapping[str, Any], settings: TriggersSettings) -> bool:
    if d["decision"] == "yes":
        return True
    # "not new" says the subject is still the one that alerted
    same = d["decision"] == "unsure" and d.get("new") is False
    return same and bool(d["confidence"] >= settings.escalate_confidence)


def present_spans(
    compiled: Mapping[str, Any],
    said_yes: Iterable[float],
    hype: Iterable[tuple[float, float, int]],
) -> list[tuple[float, float]] | None:
    """When a trigger's subject was there, or None if each match stands on its own."""
    mention, level = compiled.get("mode") == "mention", compiled.get("min_hype")
    if not mention and level is None:
        return None
    spans = [(at, at) for at in said_yes] if mention else []
    if level is not None:
        spans += [(start, end) for start, end, score in hype if score >= level]
    return spans


def conversation(
    alerts: Sequence[Alerted], present: Iterable[tuple[float, float]], at: float, end_s: float
) -> list[Alerted]:
    """The alerts already sent in the conversation `at` belongs to."""
    spans = sorted([(at, at), *present, *((a.at, a.at) for a in alerts)])
    first, reach = spans[0]
    for start, end in spans[1:]:
        if start - reach >= end_s:
            if first <= at <= reach:
                break
            first = start
        reach = max(reach, end)
    return sorted((a for a in alerts if first <= a.at <= reach), key=lambda a: a.at)


def history_of(
    alerts: Sequence[Alerted],
    present: Sequence[tuple[float, float]] | None,
    at: float,
    settings: TriggersSettings,
    *,
    mention: bool,
) -> History:
    recent = recent_alerts(alerts, at, settings.double_check_s)
    if present is None:
        return History(recent)
    current = conversation(alerts, present, at, settings.conversation_end_s)
    # an open conversation can be older than the recent alerts, and the models still compare with it
    shown = sorted({*recent, *current}, key=lambda a: a.at)[-ALERTED_MAX:]
    held = mention and is_recent(current, at, settings.conversation_gap_s)
    ended = False if mention else None
    return History(shown, True if current else ended, held)


async def _alerts(
    db: AsyncSession, triggers: Sequence[uuid.UUID], *within: ColumnElement[bool]
) -> dict[uuid.UUID, list[Alerted]]:
    rows = await db.execute(
        select(Alert.trigger_id, Alert.id, Alert.stream_time, Alert.context, Alert.quote).where(
            Alert.kind == ALERT_TRIGGER, Alert.trigger_id.in_(triggers), *within
        )
    )
    found: dict[uuid.UUID, list[Alerted]] = {trigger: [] for trigger in triggers}
    for trigger, alert, stream_time, headline, quote in rows:
        assert trigger is not None
        found[trigger].append(Alerted(str(alert), stream_time, headline or "", quote or ""))
    return found


async def load_alerted(
    db: AsyncSession, triggers: Sequence[uuid.UUID], at: float, ahead_s: float
) -> dict[uuid.UUID, list[Alerted]]:
    found = await _alerts(
        db, triggers, Alert.stream_time >= at - ALERTED_FOR_S, Alert.stream_time < at + ahead_s
    )
    return {trigger: recent_alerts(alerts, at, ahead_s) for trigger, alerts in found.items()}


async def _present(
    db: AsyncSession, trigger: Trigger, since: float, until: float, settings: TriggersSettings
) -> list[tuple[float, float]] | None:
    compiled = trigger.compiled
    said_yes: Sequence[float] = []
    hype: list[tuple[float, float, int]] = []
    if compiled.get("mode") == "mention":
        own = {"trigger_id": str(trigger.id)}
        maybe = [{**own, "decision": "yes"}, {**own, "decision": "unsure", "new": False}]
        judged = await db.execute(
            select(TriggerEvaluation.stream_time_start, TriggerEvaluation.decisions).where(
                TriggerEvaluation.stream_id == trigger.stream_id,
                TriggerEvaluation.stream_time_start.between(since, until),
                or_(*(TriggerEvaluation.decisions.contains([m]) for m in maybe)),
            )
        )
        said_yes = [
            at
            for at, decisions in judged
            if any(
                d["trigger_id"] == own["trigger_id"]
                and d["stage"] in ("verifier", "confirmer")
                and shows_subject(d, settings)
                for d in decisions
            )
        ]
    if (level := compiled.get("min_hype")) is not None:
        rows = await db.execute(
            select(HypePoint.window_start, HypePoint.window_end, HypePoint.score).where(
                HypePoint.stream_id == trigger.stream_id,
                HypePoint.window_end >= since,
                HypePoint.window_start <= until,
                HypePoint.score >= level,
            )
        )
        hype = [(start, end, score) for start, end, score in rows]
    return present_spans(compiled, said_yes, hype)


async def load_histories(
    db: AsyncSession,
    triggers: Sequence[uuid.UUID],
    at: float,
    settings: TriggersSettings,
    *,
    unjudged: Sequence[float] = (),
) -> dict[uuid.UUID, History]:
    """`unjudged` holds the times of speech nobody has checked, which may be about any mention."""
    alerts = await _alerts(db, triggers)
    histories = {}
    for trigger in await db.scalars(select(Trigger).where(Trigger.id.in_(triggers))):
        own = alerts[trigger.id]
        times = [at, *(a.at for a in own)]
        # with no alert there is no conversation to keep open, so nothing more is read
        present = await _present(db, trigger, min(times), max(times), settings) if own else None
        mention = trigger.compiled.get("mode") == "mention"
        if mention and present is not None:
            present += [(t, t) for t in unjudged]
        histories[trigger.id] = history_of(own, present, at, settings, mention=mention)
    return histories
