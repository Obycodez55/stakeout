import asyncio
import re
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import structlog
from redis.asyncio import Redis
from sqlalchemy import func, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from stakeout_capture.chat import ReplayWindow, ReplayWindows, read_chat
from stakeout_capture.ended import publish_capture_ended
from stakeout_contracts import ChatReplayMessage, ChatReplayWindow
from stakeout_shared.bus import CHAT_REPLAY, publish
from stakeout_shared.db import (
    ENDED_REPLAY_DONE,
    SOURCE_FILE,
    STREAM_ENDED,
    STREAM_LIVE,
    CaptureSession,
    Stream,
    create_engine,
)
from stakeout_shared.redis import create_redis
from stakeout_shared.replays import (
    FrameEntry,
    ReplayManifest,
    audio_file,
    read_manifest,
    verify_media,
)
from stakeout_shared.segments import SegmentFrame, publish_segment, replay_stream_id
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client

Pace = Literal["realtime", "fast"]

PLATFORM_REPLAY = "replay"

log = structlog.get_logger("stakeout.replay")

_RUN_ID = re.compile(r"[A-Za-z0-9_-]+")


class ReplayMediaError(RuntimeError):
    pass


class ReplayRunIdTakenError(RuntimeError):
    pass


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


def check_run_id(run_id: str) -> str:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError(f"run id {run_id!r} may only contain letters, digits, '-' and '_'")
    return run_id


def pace_delay(pace: Pace, stream_time: float, elapsed: float) -> float:
    if pace == "fast":
        return 0.0
    return max(0.0, stream_time - elapsed)


async def _register_stream(
    conn: AsyncConnection, manifest: ReplayManifest, stream_id: str
) -> uuid.UUID:
    provenance = manifest.provenance
    result = await conn.execute(
        insert(Stream)
        .values(
            stream_id=stream_id,
            platform=PLATFORM_REPLAY,
            url=provenance.origin,
            title=provenance.title or manifest.name,
            origin_stream_id=provenance.origin_stream_id,
            start_offset=provenance.start_offset,
            status=STREAM_LIVE,
        )
        .on_conflict_do_update(
            index_elements=[Stream.stream_id],
            set_={"status": STREAM_LIVE, "updated_at": func.now()},
        )
        .returning(Stream.id)
    )
    stream_pk: uuid.UUID = result.scalar_one()
    return stream_pk


async def _register(
    engine: AsyncEngine, manifest: ReplayManifest, stream_id: str, run_id: str
) -> uuid.UUID:
    async with engine.begin() as conn:
        stream_pk = await _register_stream(conn, manifest, stream_id)
        stmt = insert(CaptureSession).values(
            id=run_id, stream_id=stream_pk, source=SOURCE_FILE, last_heartbeat_at=func.now()
        )
        reopened = await conn.scalar(
            stmt.on_conflict_do_update(
                index_elements=[CaptureSession.id],
                set_={
                    "started_at": func.now(),
                    "ended_at": None,
                    "ended_reason": None,
                    "last_seq": None,
                    "last_heartbeat_at": func.now(),
                },
                where=CaptureSession.stream_id == stmt.excluded.stream_id,
            ).returning(CaptureSession.id)
        )
        if reopened is None:
            raise ReplayRunIdTakenError(
                f"run id {run_id!r} is already used by another replay set; pick another --run-id"
            )
    return stream_pk


async def _heartbeat(engine: AsyncEngine, run_id: str, seq: int) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(CaptureSession)
            .where(CaptureSession.id == run_id)
            .values(last_seq=seq, last_heartbeat_at=func.now())
        )


async def _finish(engine: AsyncEngine, stream_pk: uuid.UUID, run_id: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(CaptureSession)
            .where(CaptureSession.id == run_id)
            .values(ended_at=func.now(), ended_reason=ENDED_REPLAY_DONE)
        )
        await conn.execute(
            update(Stream)
            .where(Stream.id == stream_pk)
            .values(status=STREAM_ENDED, updated_at=func.now())
        )


async def _publish_chat_windows(
    redis: Redis, settings: Settings, stream_id: str, windows: list[ReplayWindow]
) -> None:
    for window in windows:
        await publish(
            redis,
            CHAT_REPLAY,
            "ChatReplayWindow",
            f"{stream_id}:chat:{window.window_start}",
            ChatReplayWindow(
                stream_id=stream_id,
                window_start=window.window_start,
                window_end=window.window_end,
                chat_available=window.chat_available,
                messages=[
                    ChatReplayMessage(
                        stream_time=m.stream_time,
                        author_hash=m.author_hash,
                        text=m.text,
                        emotes=m.emotes,
                    )
                    for m in window.messages
                ],
            ),
            settings.bus,
        )


def _load_chat(set_dir: Path, manifest: ReplayManifest) -> ReplayWindows:
    lines = read_chat(set_dir) if manifest.chat is not None else None
    if manifest.chat is not None and lines is None:
        log.warning("replay.chat_missing", set=manifest.name)
    return ReplayWindows(lines, manifest.duration)


def frames_in(frames: Sequence[FrameEntry], start: float, duration: float) -> list[FrameEntry]:
    return [f for f in frames if start <= f.stream_time < start + duration]


async def register_replay(set_dir: Path, settings: Settings, *, run_id: str) -> str:
    """Create the run's stream row, so follows and triggers can exist before playback starts."""
    manifest = read_manifest(set_dir)
    stream_id = replay_stream_id(manifest.name, check_run_id(run_id))
    engine = create_engine(settings.database)
    try:
        async with engine.begin() as conn:
            await _register_stream(conn, manifest, stream_id)
    finally:
        await engine.dispose()
    return stream_id


async def play_replay(
    set_dir: Path,
    settings: Settings,
    *,
    run_id: str | None = None,
    pace: Pace = "realtime",
) -> str:
    manifest = read_manifest(set_dir)
    check = verify_media(set_dir, manifest)
    if check.missing:
        raise ReplayMediaError(
            f"replay set {manifest.name!r} is missing {len(check.missing)} media files "
            f"(first: {check.missing[0]}); rebuild it with `just replay-build`"
        )
    if check.changed:
        # Media rebuilt from provenance needn't be byte-identical; labels key on stream_time.
        log.warning("replay.media_changed", set=manifest.name, files=len(check.changed))
    run_id = check_run_id(run_id or new_run_id())
    stream_id = replay_stream_id(manifest.name, run_id)
    audio = manifest.audio
    chat = _load_chat(set_dir, manifest)
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    try:
        stream_pk = await _register(engine, manifest, stream_id, run_id)
        log.info("replay.registered", stream_id=stream_id, id=str(stream_pk), capture_id=run_id)
        async with create_s3_client(settings.storage) as s3:
            started = time.monotonic()
            for seq in range(audio.chunk_count):
                stream_time = audio.chunk_stream_time(seq)
                # A live segmenter only has a chunk once it has ended.
                end = stream_time + audio.chunk_duration(seq)
                await asyncio.sleep(pace_delay(pace, end, time.monotonic() - started))
                frames = [
                    SegmentFrame(f.stream_time, f.reason, (set_dir / f.file).read_bytes())
                    for f in frames_in(manifest.frames, stream_time, audio.chunk_duration(seq))
                ]
                await publish_segment(
                    redis,
                    s3,
                    bucket=settings.storage.bucket,
                    bus=settings.bus,
                    stream_id=stream_id,
                    source="file",
                    capture_id=run_id,
                    seq=seq,
                    stream_time=stream_time,
                    audio=(set_dir / audio_file(seq)).read_bytes(),
                    frames=frames,
                )
                await _publish_chat_windows(redis, settings, stream_id, chat.ready(end))
                await _heartbeat(engine, run_id, seq)
            await _publish_chat_windows(redis, settings, stream_id, chat.ready(manifest.duration))
        await _finish(engine, stream_pk, run_id)
        await publish_capture_ended(
            redis,
            settings.bus,
            stream_id=stream_id,
            capture_id=run_id,
            last_seq=audio.chunk_count - 1 if audio.chunk_count else None,
            reason=ENDED_REPLAY_DONE,
        )
    finally:
        await redis.aclose()
        await engine.dispose()
    return stream_id
