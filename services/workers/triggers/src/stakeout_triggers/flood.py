from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_shared.db import ALERT_AUTOMATIC, ALERT_HYPE, Alert, Follow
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
    limit = settings.unprompted_per_hour
    if limit == 0:
        return False
    # Alerts are decided out of stream-time order, so every hour containing this one counts.
    times = sorted([at for _, at in nearby] + [stream_time])
    return not any(
        start <= stream_time <= end and end - start < _HOUR_S
        for start, end in zip(times, times[limit:], strict=False)
    )
