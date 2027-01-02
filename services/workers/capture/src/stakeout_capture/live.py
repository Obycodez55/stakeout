import asyncio
import contextlib
import contextvars
import socket
import subprocess
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import structlog
from redis.asyncio import Redis
from sqlalchemy import and_, exists, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_capture.pipeline import (
    CHUNK_SECONDS,
    SAMPLE_RATE,
    CapturedFrame,
    Pipeline,
    ToolMissingError,
    find_tool,
    source_command,
    stream_time_offset,
    wav_bytes,
)
from stakeout_contracts import CaptureRequested
from stakeout_shared.anchor import stream_anchor
from stakeout_shared.bus import CAPTURE_REQUESTED, consume, log_unknown_value, stop_on_signals
from stakeout_shared.capture_switch import PLATFORMS, capture_switches
from stakeout_shared.db import (
    ENDED_KILL_SWITCH,
    ENDED_NO_FOLLOWERS,
    ENDED_PIPELINE_ERROR,
    ENDED_STREAM_ENDED,
    ENDED_WORKER_LOST,
    SOURCE_SERVER,
    STREAM_CAPTURE_DISABLED,
    STREAM_ENDED,
    STREAM_ERROR,
    STREAM_LIVE,
    CaptureSession,
    Follow,
    Stream,
    create_engine,
    uuid7,
)
from stakeout_shared.platforms import (
    StreamNotLiveError,
    UnsupportedUrlError,
    hls_playlist_ended,
    resolve,
    youtube_watch_url,
)
from stakeout_shared.redis import create_redis
from stakeout_shared.segments import (
    SegmentFrame,
    publish_capture_ended,
    publish_segment,
)
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client, create_s3_client

STAGE = "capture"
HEARTBEAT_SECONDS = 10.0
STALE_AFTER = timedelta(seconds=30)
STALL_SECONDS = 60.0
FIRST_AUDIO_SECONDS = 45.0
BACKOFF_SECONDS = (2.0, 5.0, 15.0, 30.0)
MAX_DEATHS = 5
DEATH_WINDOW_SECONDS = 600.0
STOP_WAIT_SECONDS = 15.0
LAGGING_SECONDS = 10.0
UNFOLLOWED_SECONDS = 45.0

log = structlog.get_logger("stakeout.capture.live")


@dataclass(frozen=True)
class LiveStream:
    pk: uuid.UUID
    stream_id: str
    platform: str
    url: str
    media_url: str
    broadcast_started_at: datetime | None


class CapturePipeline(Protocol):
    first_sample_at: datetime | None
    source_bytes: int
    errors: deque[str]

    async def start(self) -> None: ...
    async def read_chunk(self, stall_seconds: float) -> bytes: ...
    async def take_frames(self, start_ms: int, end_ms: int) -> list[CapturedFrame]: ...
    def exit_codes(self) -> list[int | None]: ...
    async def stop(self) -> None: ...


MakePipeline = Callable[[LiveStream], CapturePipeline]
CheckLive = Callable[[LiveStream], Awaitable[bool]]


def make_pipeline(stream: LiveStream) -> CapturePipeline:
    return Pipeline(source_command(stream.platform, stream.media_url), stream.platform)


async def broadcast_live(stream: LiveStream) -> bool:
    if stream.platform == "hls":
        return not await asyncio.to_thread(hls_playlist_ended, stream.media_url)
    try:
        resolved = await resolve(stream.url)
    except (StreamNotLiveError, UnsupportedUrlError):
        return False
    return resolved.live and resolved.stream_id == stream.stream_id


def media_url_for(stream: Stream) -> str:
    if stream.platform == "youtube" and stream.stream_id.startswith("yt:"):
        return youtube_watch_url(stream.stream_id.removeprefix("yt:"))
    return stream.url


def backoff_delay(deaths: int, backoff: Sequence[float] = BACKOFF_SECONDS) -> float:
    return backoff[min(deaths, len(backoff)) - 1]


def recent_deaths(deaths: deque[float], now: float) -> int:
    while deaths and now - deaths[0] > DEATH_WINDOW_SECONDS:
        deaths.popleft()
    return len(deaths)


def stall_reason(source_bytes_before: int, source_bytes_now: int) -> str:
    if source_bytes_now == 0:
        return "source sent no data"
    if source_bytes_now == source_bytes_before:
        return "source stopped sending data"
    return "source is sending data but ffmpeg produced no audio"


def capture_lag(first_sample_at: datetime | None, media_seconds: float, now: datetime) -> float:
    if first_sample_at is None:
        return 0.0
    return (now - first_sample_at).total_seconds() - media_seconds


def tool_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    for tool, args in (
        ("yt-dlp", ["--version"]),
        ("streamlink", ["--version"]),
        ("ffmpeg", ["-version"]),
    ):
        try:
            result = subprocess.run(
                [find_tool(tool), *args], capture_output=True, text=True, check=True
            )
        except (ToolMissingError, subprocess.CalledProcessError) as exc:
            log.error("capture.tool_missing", tool=tool, error=str(exc))
            continue
        first_line = result.stdout.splitlines()[0]
        versions[tool] = first_line.split()[2] if tool == "ffmpeg" else first_line.split()[-1]
    return versions


@dataclass
class Capture:
    stream: LiveStream
    session_id: str | None = None
    pipeline: CapturePipeline | None = None
    next_seq: int = 0
    last_seq: int | None = None
    media_seconds: float = 0.0
    offset: float | None = None
    stopping: str | None = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    deaths: deque[float] = field(default_factory=deque)
    task: asyncio.Task[None] | None = None


class CaptureWorker:
    def __init__(
        self,
        settings: Settings,
        engine: AsyncEngine,
        redis: Redis,
        s3: S3Client,
        *,
        pipelines: MakePipeline = make_pipeline,
        check_live: CheckLive = broadcast_live,
        backoff: Sequence[float] = BACKOFF_SECONDS,
        versions: dict[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.redis = redis
        self.s3 = s3
        self.pipelines = pipelines
        self.check_live = check_live
        self.backoff = backoff
        self.versions = versions or {}
        self.clock = clock
        self.captures: dict[uuid.UUID, Capture] = {}
        self.unfollowed_since: dict[uuid.UUID, float] = {}

    async def handle_request(self, msg: CaptureRequested) -> None:
        async with AsyncSession(self.engine) as db:
            handled = await db.scalar(
                select(CaptureSession.id).where(CaptureSession.request_id == msg.request_id)
            )
            stream = await db.scalar(select(Stream).where(Stream.stream_id == msg.stream_id))
        if handled is not None:
            log.info("capture.request_duplicate", request_id=msg.request_id, capture_id=handled)
            return
        if stream is None:
            log.warning("capture.unknown_stream", stream_id=msg.stream_id)
            return
        if stream.platform not in PLATFORMS:
            log_unknown_value("platform", stream.platform)
            return
        if stream.status != STREAM_LIVE:
            log.info("capture.request_skipped", stream_id=msg.stream_id, status=stream.status)
            return
        switches = await capture_switches(self.redis, self.settings.capture)
        if not switches[stream.platform]:
            if not await self._has_open_session(stream.id):
                await self._set_status(stream.id, STREAM_CAPTURE_DISABLED)
            log.info("capture.disabled", stream_id=msg.stream_id, platform=stream.platform)
            return
        await self.start(
            LiveStream(
                pk=stream.id,
                stream_id=stream.stream_id,
                platform=stream.platform,
                url=stream.url,
                media_url=msg.media_url,
                broadcast_started_at=stream.broadcast_started_at,
            ),
            request_id=msg.request_id,
        )

    async def start(self, stream: LiveStream, request_id: str | None = None) -> bool:
        if stream.pk in self.captures:
            return False
        capture = Capture(stream)
        self.captures[stream.pk] = capture
        try:
            started = await self._open_session(capture, request_id)
        except BaseException:
            self.captures.pop(stream.pk, None)
            raise
        if not started:
            self.captures.pop(stream.pk, None)
            return False
        capture.task = asyncio.create_task(self._run(capture), context=contextvars.Context())
        return True

    async def _open_session(self, capture: Capture, request_id: str | None) -> bool:
        stream = capture.stream
        await self._end_stale_sessions(stream.pk)
        session_id = str(uuid7())
        try:
            async with self.engine.begin() as conn:
                await conn.execute(
                    insert(CaptureSession).values(
                        id=session_id,
                        stream_id=stream.pk,
                        source=SOURCE_SERVER,
                        last_heartbeat_at=func.now(),
                        tool_versions=self.versions,
                        request_id=request_id,
                    )
                )
        except IntegrityError:
            log.info("capture.already_capturing", stream_id=stream.stream_id)
            return False
        capture.session_id = session_id
        capture.next_seq = 0
        capture.last_seq = None
        capture.media_seconds = 0.0
        capture.offset = None
        capture.pipeline = self.pipelines(stream)
        log.info("capture.started", stream_id=stream.stream_id, capture_id=session_id)
        try:
            await capture.pipeline.start()
        except (OSError, ToolMissingError, ValueError) as exc:
            log.error("capture.pipeline_start_failed", stream_id=stream.stream_id, error=str(exc))
        return True

    async def _run(self, capture: Capture) -> None:
        stream = capture.stream
        try:
            while True:
                await self._pump(capture)
                assert capture.pipeline is not None
                await capture.pipeline.stop()
                if capture.stopping:
                    await self._finish_stopped(capture)
                    return
                log.warning(
                    "capture.pipeline_died",
                    stream_id=stream.stream_id,
                    capture_id=capture.session_id,
                    exit_codes=capture.pipeline.exit_codes(),
                    errors=list(capture.pipeline.errors)[-5:],
                )
                if not await self.check_live(stream):
                    await self._end(capture, ENDED_STREAM_ENDED, STREAM_ENDED)
                    return
                await self._end(capture, ENDED_PIPELINE_ERROR)
                capture.deaths.append(self.clock())
                deaths = recent_deaths(capture.deaths, self.clock())
                if deaths >= MAX_DEATHS:
                    await self._set_status(stream.pk, STREAM_ERROR)
                    log.error("capture.gave_up", stream_id=stream.stream_id, deaths=deaths)
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        capture.stop_event.wait(), backoff_delay(deaths, self.backoff)
                    )
                switches = await capture_switches(self.redis, self.settings.capture)
                if not switches.get(stream.platform, True):
                    capture.stopping = capture.stopping or ENDED_KILL_SWITCH
                if capture.stopping:
                    await self._finish_stopped(capture)
                    return
                if not await self._open_session(capture, None):
                    return
        except Exception:
            log.exception("capture.crashed", stream_id=stream.stream_id)
            if capture.pipeline is not None:
                await capture.pipeline.stop()
            await self._end(capture, ENDED_PIPELINE_ERROR)
        finally:
            self.captures.pop(stream.pk, None)

    async def _pump(self, capture: Capture) -> None:
        pipeline = capture.pipeline
        assert pipeline is not None
        while not capture.stopping:
            started = pipeline.first_sample_at is not None
            source_bytes = pipeline.source_bytes
            wait = STALL_SECONDS if started else FIRST_AUDIO_SECONDS
            try:
                pcm = await pipeline.read_chunk(wait)
            except TimeoutError:
                log.warning(
                    "capture.stalled" if started else "capture.no_audio",
                    stream_id=capture.stream.stream_id,
                    capture_id=capture.session_id,
                    waited_seconds=wait,
                    reason=stall_reason(source_bytes, pipeline.source_bytes),
                    source_bytes=pipeline.source_bytes,
                    errors=list(pipeline.errors)[-5:],
                )
                return
            if not pcm:
                return
            await self._publish(capture, pcm)

    async def _publish(self, capture: Capture, pcm: bytes) -> None:
        pipeline = capture.pipeline
        assert pipeline is not None and capture.session_id is not None
        stream = capture.stream
        if capture.offset is None:
            assert pipeline.first_sample_at is not None
            anchor = await self._anchor(stream.pk)
            capture.offset = stream_time_offset(pipeline.first_sample_at, anchor)
            async with self.engine.begin() as conn:
                await conn.execute(
                    update(CaptureSession)
                    .where(CaptureSession.id == capture.session_id)
                    .values(stream_time_offset=capture.offset)
                )
        seq = capture.next_seq
        duration = len(pcm) / 2 / SAMPLE_RATE
        stream_time = capture.offset + seq * CHUNK_SECONDS
        start_ms = round(seq * CHUNK_SECONDS * 1000)
        end_ms = start_ms + round(duration * 1000)
        frames = [
            SegmentFrame(capture.offset + frame.time_ms / 1000, frame.reason, frame.jpeg)
            for frame in await pipeline.take_frames(start_ms, end_ms)
        ]
        publish_started = time.monotonic()
        await publish_segment(
            self.redis,
            self.s3,
            bucket=self.settings.storage.bucket,
            bus=self.settings.bus,
            stream_id=stream.stream_id,
            source=SOURCE_SERVER,
            capture_id=capture.session_id,
            seq=seq,
            stream_time=stream_time,
            audio=wav_bytes(pcm),
            frames=frames,
            stream_pk=stream.pk,
        )
        capture.last_seq = seq
        capture.next_seq = seq + 1
        capture.media_seconds += duration
        log.info(
            "capture.segment_published",
            stream_id=stream.stream_id,
            capture_id=capture.session_id,
            seq=seq,
            stream_time=round(stream_time, 3),
            lag_seconds=round(
                capture_lag(pipeline.first_sample_at, capture.media_seconds, datetime.now(UTC)), 2
            ),
            publish_ms=round((time.monotonic() - publish_started) * 1000),
        )

    async def _finish_stopped(self, capture: Capture) -> None:
        if capture.stopping == ENDED_KILL_SWITCH:
            await self._end(capture, ENDED_KILL_SWITCH, STREAM_CAPTURE_DISABLED)
        else:
            await self._end(capture, capture.stopping or ENDED_WORKER_LOST)

    async def _anchor(self, stream_pk: uuid.UUID) -> datetime | None:
        async with self.engine.connect() as conn:
            return await stream_anchor(conn, stream_pk)

    async def _end(self, capture: Capture, reason: str, status: str | None = None) -> None:
        # The status is stored first, so whoever hears CaptureEnded reads the new one.
        if status is not None:
            await self._set_status(capture.stream.pk, status)
        if capture.session_id is not None:
            await self._end_session(
                capture.session_id, capture.stream.stream_id, reason, capture.last_seq
            )
            capture.session_id = None
        log.info("capture.ended", stream_id=capture.stream.stream_id, reason=reason)

    async def _end_session(
        self, session_id: str, stream_id: str, reason: str, last_seq: int | None
    ) -> None:
        values: dict[str, Any] = {"ended_at": func.now(), "ended_reason": reason}
        if last_seq is not None:
            values["last_seq"] = last_seq
        async with self.engine.begin() as conn:
            ended = (
                await conn.execute(
                    update(CaptureSession)
                    .where(CaptureSession.id == session_id, CaptureSession.ended_at.is_(None))
                    .values(**values)
                    .returning(CaptureSession.last_seq)
                )
            ).one_or_none()
        if ended is not None:
            await publish_capture_ended(
                self.redis,
                self.settings.bus,
                stream_id=stream_id,
                capture_id=session_id,
                last_seq=ended[0],
                reason=reason,
            )

    async def _has_open_session(self, stream_pk: uuid.UUID) -> bool:
        async with AsyncSession(self.engine) as db:
            return bool(
                await db.scalar(
                    select(
                        exists().where(
                            CaptureSession.stream_id == stream_pk,
                            CaptureSession.ended_at.is_(None),
                        )
                    )
                )
            )

    async def _set_status(self, stream_pk: uuid.UUID, status: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                update(Stream)
                .where(Stream.id == stream_pk)
                .values(status=status, updated_at=func.now())
            )

    async def _end_stale_sessions(self, stream_pk: uuid.UUID | None = None) -> None:
        last_sign_of_life = func.coalesce(
            CaptureSession.last_heartbeat_at, CaptureSession.started_at
        )
        query = (
            select(CaptureSession.id, Stream.stream_id, CaptureSession.last_seq)
            .join(Stream, Stream.id == CaptureSession.stream_id)
            .where(
                CaptureSession.source == SOURCE_SERVER,
                CaptureSession.ended_at.is_(None),
                last_sign_of_life < func.now() - STALE_AFTER,
            )
        )
        if stream_pk is not None:
            query = query.where(CaptureSession.stream_id == stream_pk)
        owned = {c.session_id for c in self.captures.values() if c.session_id}
        async with self.engine.connect() as conn:
            stale = (await conn.execute(query)).all()
        for session_id, stream_id, last_seq in stale:
            if session_id in owned:
                continue
            log.warning("capture.session_lost", stream_id=stream_id, capture_id=session_id)
            await self._end_session(session_id, stream_id, ENDED_WORKER_LOST, last_seq)

    async def tick(self) -> None:
        switches = await capture_switches(self.redis, self.settings.capture)
        for capture in list(self.captures.values()):
            if not switches.get(capture.stream.platform, True) and not capture.stopping:
                log.info("capture.kill_switch", stream_id=capture.stream.stream_id)
                await self.stop(capture, ENDED_KILL_SWITCH)
        await self._stop_unfollowed()
        await self._heartbeat()
        await self._end_stale_sessions()
        await self._resume_live_streams(switches)

    # The wait covers a quick unfollow and refollow, and a follow that is written only after its
    # capture request has already been published.
    async def _stop_unfollowed(self) -> None:
        running = [pk for pk, capture in self.captures.items() if not capture.stopping]
        async with AsyncSession(self.engine) as db:
            followed = set(
                await db.scalars(select(Follow.stream_id).where(Follow.stream_id.in_(running)))
            )
        now = self.clock()
        self.unfollowed_since = {
            pk: self.unfollowed_since.get(pk, now) for pk in running if pk not in followed
        }
        overdue = [
            capture
            for pk, since in self.unfollowed_since.items()
            if now - since >= UNFOLLOWED_SECONDS and (capture := self.captures.get(pk))
        ]
        for capture in overdue:
            log.info("capture.no_followers", stream_id=capture.stream.stream_id)
        await asyncio.gather(*(self.stop(capture, ENDED_NO_FOLLOWERS) for capture in overdue))

    async def _heartbeat(self) -> None:
        async with self.engine.begin() as conn:
            for capture in self.captures.values():
                if capture.session_id is None or capture.stopping:
                    continue
                self._log_lag(capture)
                await conn.execute(
                    update(CaptureSession)
                    .where(CaptureSession.id == capture.session_id)
                    .values(last_heartbeat_at=func.now(), last_seq=capture.last_seq)
                )

    def _log_lag(self, capture: Capture) -> None:
        first_sample_at = capture.pipeline.first_sample_at if capture.pipeline else None
        if first_sample_at is None:
            return
        lag = capture_lag(first_sample_at, capture.media_seconds, datetime.now(UTC))
        fields = {
            "stream_id": capture.stream.stream_id,
            "capture_id": capture.session_id,
            "lag_seconds": round(lag, 1),
            "last_seq": capture.last_seq,
        }
        if lag > LAGGING_SECONDS:
            log.warning("capture.lagging", **fields)
        else:
            log.info("capture.lag", **fields)

    async def _resume_live_streams(self, switches: dict[str, bool]) -> None:
        open_session = exists().where(
            and_(CaptureSession.stream_id == Stream.id, CaptureSession.ended_at.is_(None))
        )
        async with AsyncSession(self.engine) as db:
            streams = (
                await db.scalars(
                    select(Stream).where(
                        Stream.status == STREAM_LIVE,
                        Stream.platform.in_(PLATFORMS),
                        exists().where(Follow.stream_id == Stream.id),
                        ~open_session,
                    )
                )
            ).all()
        for stream in streams:
            if stream.id in self.captures:
                continue
            if not switches[stream.platform]:
                await self._set_status(stream.id, STREAM_CAPTURE_DISABLED)
                continue
            log.info("capture.resuming", stream_id=stream.stream_id)
            await self.start(
                LiveStream(
                    pk=stream.id,
                    stream_id=stream.stream_id,
                    platform=stream.platform,
                    url=stream.url,
                    media_url=media_url_for(stream),
                    broadcast_started_at=stream.broadcast_started_at,
                )
            )

    async def stop(self, capture: Capture, reason: str) -> None:
        capture.stopping = reason
        capture.stop_event.set()
        if capture.pipeline is not None:
            await capture.pipeline.stop()
        if capture.task is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(capture.task), STOP_WAIT_SECONDS)

    async def shutdown(self) -> None:
        await asyncio.gather(
            *(self.stop(capture, ENDED_WORKER_LOST) for capture in list(self.captures.values()))
        )

    async def heartbeat_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("capture.tick_failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), HEARTBEAT_SECONDS)


async def run_worker(settings: Settings) -> None:
    stop = asyncio.Event()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    try:
        async with create_s3_client(settings.storage) as s3:
            versions = await asyncio.to_thread(tool_versions)
            worker = CaptureWorker(settings, engine, redis, s3, versions=versions)
            log.info("capture.worker_started", tools=versions)
            with stop_on_signals(stop):
                heartbeats = asyncio.create_task(worker.heartbeat_loop(stop))
                try:
                    await consume(
                        redis,
                        stage=STAGE,
                        stream=CAPTURE_REQUESTED,
                        group=STAGE,
                        consumer=socket.gethostname(),
                        model=CaptureRequested,
                        handler=worker.handle_request,
                        bus=settings.bus,
                        stop=stop,
                    )
                finally:
                    stop.set()
                    await heartbeats
                    await worker.shutdown()
    finally:
        await redis.aclose()
        await engine.dispose()
