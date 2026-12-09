from redis.asyncio import Redis

from stakeout_contracts import CaptureEnded
from stakeout_shared.bus import CAPTURE_ENDED, publish
from stakeout_shared.settings import BusSettings


def ended_message_id(stream_id: str, capture_id: str) -> str:
    return f"{stream_id}:{capture_id}:ended"


async def publish_capture_ended(
    redis: Redis,
    bus: BusSettings,
    *,
    stream_id: str,
    capture_id: str,
    last_seq: int | None,
    reason: str,
) -> None:
    await publish(
        redis,
        CAPTURE_ENDED,
        "CaptureEnded",
        ended_message_id(stream_id, capture_id),
        CaptureEnded(stream_id=stream_id, capture_id=capture_id, last_seq=last_seq, reason=reason),
        bus,
    )
