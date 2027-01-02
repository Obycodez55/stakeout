"""A browser's capture sessions, and publishing its sound into them."""

import uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy import exists, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api import opus
from stakeout_shared.anchor import stream_anchor
from stakeout_shared.capture_switch import BROWSER, PLATFORMS, capture_enabled
from stakeout_shared.db import (
    SOURCE_EXTENSION,
    SOURCE_SERVER,
    STREAM_ENDED,
    STREAM_LIVE,
    CaptureSession,
    Follow,
    Stream,
    uuid7,
)
from stakeout_shared.segments import (
    CHUNK_SECONDS,
    SAMPLE_RATE,
    publish_capture_ended,
    publish_segment,
    wav_bytes,
)
from stakeout_shared.settings import CaptureSettings, Settings
from stakeout_shared.storage import S3Client

STATE_TTL_SECONDS = 48 * 3600
# Not worth transcribing what is left after cutting off the sound already covered.
MIN_SAMPLES = SAMPLE_RATE // 10
# The first chunk fixes where seq 0 sits, and if it arrives as late as the 60 s a browser keeps,
# every later one lands that far ahead of the clock.
AHEAD_SECONDS = 60.0

# A browser may skip or lose chunks, but consumers wait for every seq below the one they hold,
# so published seqs are numbered here. A chunk sent again gets the number it had.
_NUMBER = """
local seq = redis.call('HGET', KEYS[1], ARGV[1])
if not seq then
  seq = redis.call('HLEN', KEYS[1])
  redis.call('HSET', KEYS[1], ARGV[1], seq)
  redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return tonumber(seq)
"""

log = structlog.get_logger("stakeout.api.ingest")


class Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _numbers_key(capture_id: str) -> str:
    return f"stakeout:ingest:{capture_id}:numbers"


def _published_key(capture_id: str) -> str:
    return f"stakeout:ingest:{capture_id}:published"


async def open_browser_session(
    engine: AsyncEngine,
    redis: Redis,
    capture: CaptureSettings,
    user: uuid.UUID,
    browser: uuid.UUID,
    stream_id: str,
) -> str:
    """The stream's open session for this browser, opening one if the stream has none."""
    if not await capture_enabled(redis, capture, BROWSER):
        raise Refused("capture_disabled")
    async with engine.connect() as conn:
        stream = (
            await conn.execute(
                select(Stream.id, Stream.status).where(
                    Stream.stream_id == stream_id, Stream.platform.in_(PLATFORMS)
                )
            )
        ).one_or_none()
        if stream is None:
            raise Refused("unknown_stream")
        followed = await conn.scalar(
            select(Follow.id).where(Follow.user_id == user, Follow.stream_id == stream.id)
        )
    if followed is None:
        raise Refused("not_following")
    if stream.status == STREAM_ENDED:
        raise Refused("stream_ended")
    capture_id = str(uuid7())
    try:
        async with engine.begin() as conn:
            await conn.execute(
                insert(CaptureSession).values(
                    id=capture_id,
                    stream_id=stream.id,
                    source=SOURCE_EXTENSION,
                    browser_id=browser,
                )
            )
            await conn.execute(
                update(Stream)
                .where(Stream.id == stream.id)
                .values(status=STREAM_LIVE, updated_at=func.now())
            )
    except IntegrityError:
        # the index on open sessions decides who was first
        async with engine.connect() as conn:
            holder = (
                await conn.execute(
                    select(CaptureSession.id, CaptureSession.browser_id).where(
                        CaptureSession.stream_id == stream.id, CaptureSession.ended_at.is_(None)
                    )
                )
            ).one_or_none()
        if holder is None or holder.browser_id != browser:
            raise Refused("already_watched") from None
        return str(holder.id)
    log.info("ingest.session_opened", stream_id=stream_id, capture_id=capture_id)
    return capture_id


async def _session(engine: AsyncEngine, browser: uuid.UUID, capture_id: str) -> Any:
    query = (
        select(
            CaptureSession.stream_id.label("stream_pk"),
            CaptureSession.ended_at,
            CaptureSession.ended_reason,
            CaptureSession.last_heartbeat_at,
            CaptureSession.stream_time_offset,
            Stream.stream_id,
        )
        .join(Stream, Stream.id == CaptureSession.stream_id)
        .where(CaptureSession.id == capture_id, CaptureSession.browser_id == browser)
    )
    async with engine.connect() as conn:
        row = (await conn.execute(query)).one_or_none()
    if row is None:
        raise Refused("unknown_session")
    return row


async def end_browser_session(
    engine: AsyncEngine,
    redis: Redis,
    settings: Settings,
    browser: uuid.UUID,
    capture_id: str,
    reason: str,
) -> str:
    """Why the session ended, which is `reason` unless it already had."""
    session = await _session(engine, browser, capture_id)
    async with engine.begin() as conn:
        closed = (
            await conn.execute(
                update(CaptureSession)
                .where(CaptureSession.id == capture_id, CaptureSession.ended_at.is_(None))
                .values(ended_at=func.now(), ended_reason=reason)
                .returning(CaptureSession.last_seq)
            )
        ).one_or_none()
    if closed is None:
        return str((await _session(engine, browser, capture_id)).ended_reason)
    await publish_capture_ended(
        redis,
        settings.bus,
        stream_id=session.stream_id,
        capture_id=capture_id,
        last_seq=closed.last_seq,
        reason=reason,
    )
    log.info("ingest.session_ended", capture_id=capture_id, reason=reason)
    return reason


async def open_sessions(engine: AsyncEngine, browser: uuid.UUID) -> list[str]:
    async with engine.connect() as conn:
        return list(
            await conn.scalars(
                select(CaptureSession.id).where(
                    CaptureSession.browser_id == browser, CaptureSession.ended_at.is_(None)
                )
            )
        )


async def _place_first_chunk(
    engine: AsyncEngine, session: Any, capture_id: str, seq: int, seconds: float
) -> float:
    """The stream time of the session's seq 0, by the clock, fixed by whichever chunk is first."""
    async with engine.begin() as conn:
        anchor = await stream_anchor(conn, session.stream_pk)
        assert anchor is not None  # this session is one of the stream's
        started = (datetime.now(UTC) - anchor).total_seconds() - seconds
        offset = max(0.0, started) - seq * CHUNK_SECONDS
        stored = await conn.scalar(
            update(CaptureSession)
            .where(CaptureSession.id == capture_id, CaptureSession.last_heartbeat_at.is_(None))
            .values(stream_time_offset=offset, last_heartbeat_at=func.now())
            .returning(CaptureSession.stream_time_offset)
        )
        if stored is None:
            stored = await conn.scalar(
                select(CaptureSession.stream_time_offset).where(CaptureSession.id == capture_id)
            )
    assert stored is not None
    return float(stored)


async def _clock(engine: AsyncEngine, stream_pk: uuid.UUID) -> float:
    """The stream time it is now."""
    async with engine.connect() as conn:
        anchor = await stream_anchor(conn, stream_pk)
    assert anchor is not None  # the caller has a session of this stream
    return (datetime.now(UTC) - anchor).total_seconds()


async def _covered_until(
    engine: AsyncEngine, redis: Redis, stream_pk: uuid.UUID, capture_id: str
) -> float:
    """Where the stream's earlier sessions got to, in stream time."""
    query = select(
        CaptureSession.id,
        CaptureSession.source,
        CaptureSession.stream_time_offset,
        CaptureSession.last_seq,
    ).where(
        CaptureSession.stream_id == stream_pk,
        CaptureSession.id != capture_id,
        CaptureSession.source.in_((SOURCE_SERVER, SOURCE_EXTENSION)),
        CaptureSession.ended_at.is_not(None),
        CaptureSession.last_seq.is_not(None),
    )
    async with engine.connect() as conn:
        sessions = (await conn.execute(query)).all()
    until = 0.0
    for session in sessions:
        last_seq = session.last_seq
        if session.source == SOURCE_EXTENSION:
            # its published seqs have no gaps, so only the browser's own say how far it got
            theirs = await redis.smembers(_published_key(session.id))
            last_seq = max(map(int, theirs), default=last_seq)
        until = max(until, session.stream_time_offset + (last_seq + 1) * CHUNK_SECONDS)
    return until


async def publish_chunk(
    engine: AsyncEngine,
    redis: Redis,
    s3: S3Client,
    settings: Settings,
    browser: uuid.UUID,
    capture_id: str,
    seq: int,
    samples: int,
    data: bytes,
) -> None:
    session = await _session(engine, browser, capture_id)
    if await redis.sismember(_published_key(capture_id), str(seq)):
        return
    if session.ended_at is not None:
        async with engine.connect() as conn:
            replaced = await conn.scalar(
                select(
                    exists().where(
                        CaptureSession.stream_id == session.stream_pk,
                        CaptureSession.ended_at.is_(None),
                    )
                )
            )
        raise Refused("replaced" if replaced else "session_ended")
    if not await capture_enabled(redis, settings.capture, BROWSER):
        raise Refused("capture_disabled")
    try:
        pcm = await opus.decode(data, samples)
    except opus.AudioError as exc:
        raise Refused(exc.reason) from exc

    offset = (
        session.stream_time_offset
        if session.last_heartbeat_at is not None
        else await _place_first_chunk(engine, session, capture_id, seq, samples / SAMPLE_RATE)
    )
    stream_time = offset + seq * CHUNK_SECONDS
    # the timeline is shared, and one chunk far ahead would block every later browser session
    ends = stream_time + samples / SAMPLE_RATE
    if ends > await _clock(engine, session.stream_pk) + AHEAD_SECONDS:
        raise Refused("ahead_of_clock")
    covered = await _covered_until(engine, redis, session.stream_pk, capture_id)
    if stream_time < covered:
        pcm = pcm[round((covered - stream_time) * SAMPLE_RATE) * 2 :]
        stream_time = covered
        if len(pcm) < MIN_SAMPLES * 2:
            raise Refused("before_start")

    number = int(
        await redis.eval(_NUMBER, 1, _numbers_key(capture_id), str(seq), str(STATE_TTL_SECONDS))
    )
    await publish_segment(
        redis,
        s3,
        bucket=settings.storage.bucket,
        bus=settings.bus,
        stream_id=session.stream_id,
        source=SOURCE_EXTENSION,
        capture_id=capture_id,
        seq=number,
        stream_time=stream_time,
        audio=wav_bytes(pcm),
        stream_pk=session.stream_pk,
    )
    async with engine.begin() as conn:
        await conn.execute(
            update(CaptureSession)
            .where(CaptureSession.id == capture_id, CaptureSession.ended_at.is_(None))
            .values(
                last_seq=func.greatest(func.coalesce(CaptureSession.last_seq, 0), number),
                last_heartbeat_at=func.now(),
            )
        )
    async with redis.pipeline() as pipe:
        pipe.sadd(_published_key(capture_id), str(seq))
        pipe.expire(_published_key(capture_id), STATE_TTL_SECONDS)
        await pipe.execute()
