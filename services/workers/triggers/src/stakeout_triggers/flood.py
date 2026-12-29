import uuid
from collections.abc import Sequence
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_shared.db import (
    ALERT_AUTOMATIC,
    ALERT_HYPE,
    ALERT_TRIGGER,
    TRIGGER_REPEATING,
    Alert,
    Follow,
    Trigger,
)
from stakeout_shared.settings import TriggersSettings

_UNPROMPTED = (ALERT_HYPE, ALERT_AUTOMATIC)
_HOUR_S = 3600


# The caller holds FOR UPDATE on the follow row until its insert commits, so two alerts for one
# follower can't both pass.
async def allows(
    db: AsyncSession,
    follow: Follow,
    kind: str,
    stream_time: float,
    *,
    cooldown_s: float,
    settings: TriggersSettings,
) -> bool:
    nearby = list(
        await db.execute(
            select(Alert.kind, Alert.stream_time).where(
                Alert.user_id == follow.user_id,
                Alert.stream_id == follow.stream_id,
                Alert.kind.in_(_UNPROMPTED),
                Alert.stream_time > stream_time - max(_HOUR_S, cooldown_s),
                Alert.stream_time < stream_time + max(_HOUR_S, cooldown_s),
            )
        )
    )
    for other, at in nearby:
        apart = abs(stream_time - at)
        if other == kind and apart < cooldown_s:
            return False
        if other != kind and apart <= settings.unprompted_gap_s:
            return False
    return not _over([at for _, at in nearby], stream_time, settings.unprompted_per_hour, _HOUR_S)


# Alerts are decided out of stream-time order, so every window containing this one counts.
def _over(others: Sequence[float], stream_time: float, limit: int, window_s: float) -> bool:
    times = sorted([*others, stream_time])
    return any(
        start <= stream_time <= end and end - start < window_s
        for start, end in zip(times, times[limit:], strict=False)
    )


def limit(
    nearby: Sequence[tuple[uuid.UUID | None, float, bool]],
    trigger: Trigger,
    stream_time: float,
    settings: TriggersSettings,
) -> Literal["notify", "quiet", "drop"]:
    """`nearby` is (trigger, stream time, quiet) for one person's trigger alerts on one stream."""
    if any(
        other == trigger.id and abs(stream_time - at) < settings.trigger_gap_s
        for other, at, _ in nearby
    ):
        return "drop"
    # Its only alert, so there is no later one to mention a quiet one.
    if trigger.kind != TRIGGER_REPEATING:
        return "notify"
    own = [at for other, at, quiet in nearby if other == trigger.id and not quiet]
    every = [at for _, at, quiet in nearby if not quiet]
    if _over(own, stream_time, settings.trigger_per_window, settings.trigger_window_s) or _over(
        every, stream_time, settings.trigger_per_hour, _HOUR_S
    ):
        return "quiet"
    return "notify"


# The caller holds the stream's trigger alert lock until its insert commits.
async def trigger_alert(
    db: AsyncSession, trigger: Trigger, stream_time: float, settings: TriggersSettings
) -> Literal["notify", "quiet", "drop"]:
    reach = max(_HOUR_S, settings.trigger_window_s, settings.trigger_gap_s)
    result = await db.execute(
        select(Alert.trigger_id, Alert.stream_time, Alert.quiet).where(
            Alert.user_id == trigger.user_id,
            Alert.stream_id == trigger.stream_id,
            Alert.kind == ALERT_TRIGGER,
            Alert.stream_time > stream_time - reach,
            Alert.stream_time < stream_time + reach,
        )
    )
    nearby = [(other, at, quiet) for other, at, quiet in result]
    return limit(nearby, trigger, stream_time, settings)
