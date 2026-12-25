import asyncio
import contextlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import structlog
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_perception.chat.model import ChatSource, Clock
from stakeout_perception.chat.raw import RawChatLog
from stakeout_perception.chat.runner import StreamChat
from stakeout_perception.chat.sink import ChatWindowSink
from stakeout_perception.common import StreamNotRegisteredError as StreamNotRegisteredError
from stakeout_shared.anchor import stream_anchor
from stakeout_shared.bus import log_unknown_value
from stakeout_shared.db import CaptureSession, ChatWindow, Stream
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client

IDLE_STOP_SECONDS = 60.0
ANCHOR_POLL_SECONDS = 2.0
KNOWN_PLATFORMS = {"youtube", "twitch", "hls", "replay"}

log = structlog.get_logger("stakeout.perception.chat")


@dataclass(frozen=True)
class StreamRef:
    pk: uuid.UUID
    stream_id: str
    platform: str


type SourceFactory = Callable[[StreamRef], ChatSource | None]


@dataclass
class _Running:
    task: asyncio.Task[None]
    last_open: datetime


class ChatManager:
    def __init__(
        self,
        settings: Settings,
        engine: AsyncEngine,
        redis: Redis,
        s3: S3Client,
        clock: Clock,
        source_factory: SourceFactory,
        idle_stop_seconds: float = IDLE_STOP_SECONDS,
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.s3 = s3
        self.clock = clock
        self.source_factory = source_factory
        self.idle_stop_seconds = idle_stop_seconds
        self.sink = ChatWindowSink(engine, redis, settings.bus)
        self.running: dict[str, _Running] = {}
        self.wake = asyncio.Event()

    async def ensure(self, stream_id: str) -> None:
        entry = self.running.get(stream_id)
        if entry is not None and not entry.task.done():
            entry.last_open = self.clock.now()
            return
        ref = await self._stream(stream_id)
        source = self.source_factory(ref)
        if source is None:
            if ref.platform not in KNOWN_PLATFORMS:
                log_unknown_value("platform", ref.platform)
            log.info("chat.no_source", stream_id=stream_id, platform=ref.platform)
            return
        task = asyncio.create_task(self._run(ref, source))
        self.running[stream_id] = _Running(task, self.clock.now())
        log.info("chat.started", stream_id=stream_id, source=source.name)

    async def recover(self) -> None:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                select(Stream.stream_id)
                .join(CaptureSession, CaptureSession.stream_id == Stream.id)
                .where(CaptureSession.ended_at.is_(None))
                .distinct()
            )
            stream_ids = [row[0] for row in rows]
        for stream_id in stream_ids:
            await self.ensure(stream_id)

    async def check(self) -> None:
        self.wake.clear()
        crashed = []
        for stream_id, entry in list(self.running.items()):
            if entry.task.done():
                self._log_exit(stream_id, entry)
                del self.running[stream_id]
                crashed.append(stream_id)
        open_streams = await self._streams_with_open_session([*self.running, *crashed])
        now = self.clock.now()
        for stream_id, entry in list(self.running.items()):
            if stream_id in open_streams:
                entry.last_open = now
            elif (now - entry.last_open).total_seconds() >= self.idle_stop_seconds:
                await self._stop(stream_id)
        for stream_id in crashed:
            if stream_id in open_streams:
                await self.ensure(stream_id)

    async def supervise(self, stop: asyncio.Event, check_seconds: float = 5.0) -> None:
        while not stop.is_set():
            await self.check()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), check_seconds)

    async def close(self) -> None:
        for stream_id in list(self.running):
            await self._stop(stream_id)

    async def _stop(self, stream_id: str) -> None:
        entry = self.running.pop(stream_id)
        entry.task.cancel()
        await asyncio.gather(entry.task, return_exceptions=True)
        log.info("chat.stopped", stream_id=stream_id)

    def _log_exit(self, stream_id: str, entry: _Running) -> None:
        if not entry.task.cancelled() and entry.task.exception() is not None:
            log.error("chat.task_failed", stream_id=stream_id, exc_info=entry.task.exception())

    async def _run(self, ref: StreamRef, source: ChatSource) -> None:
        anchor = await self._wait_for_anchor(ref.pk)
        last_closed_end = await self._last_closed_end(ref.pk)
        chat = StreamChat(
            stream_pk=ref.pk,
            stream_id=ref.stream_id,
            source=source,
            sink=self.sink,
            raw=RawChatLog(self.s3, self.settings.storage.bucket, ref.pk, ref.stream_id),
            clock=self.clock,
            anchor=anchor,
            last_closed_end=last_closed_end,
        )
        await chat.run()

    async def _wait_for_anchor(self, stream_pk: uuid.UUID) -> datetime:
        while True:
            async with self.engine.connect() as conn:
                anchor = await stream_anchor(conn, stream_pk)
            if anchor is not None:
                return anchor
            await self.clock.sleep(ANCHOR_POLL_SECONDS)

    async def _last_closed_end(self, stream_pk: uuid.UUID) -> int | None:
        async with self.engine.connect() as conn:
            return await conn.scalar(
                select(func.max(ChatWindow.window_end)).where(ChatWindow.stream_id == stream_pk)
            )

    async def _stream(self, stream_id: str) -> StreamRef:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    select(Stream.id, Stream.platform).where(Stream.stream_id == stream_id)
                )
            ).one_or_none()
        if row is None:
            raise StreamNotRegisteredError(f"stream {stream_id!r} has no streams row")
        return StreamRef(row[0], stream_id, row[1])

    async def _streams_with_open_session(self, stream_ids: list[str]) -> set[str]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                select(Stream.stream_id)
                .join(CaptureSession, CaptureSession.stream_id == Stream.id)
                .where(CaptureSession.ended_at.is_(None), Stream.stream_id.in_(stream_ids))
                .distinct()
            )
            return {row[0] for row in rows}
