import asyncio
import functools
import http.server
import itertools
import subprocess
import threading
import urllib.request
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from structlog.testing import capture_logs

from stakeout_capture import live as live_module
from stakeout_capture.live import CaptureWorker, broadcast_live, make_pipeline
from stakeout_capture.pipeline import CHUNK_BYTES, CapturedFrame
from stakeout_contracts import CaptureEnded, CaptureRequested, MediaSegment
from stakeout_shared.bus import CAPTURE_ENDED, CAPTURE_SEGMENT
from stakeout_shared.capture_switch import set_switch
from stakeout_shared.db import CaptureSession, Follow, Stream, User, uuid7
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database", "bucket")]

VERSIONS = {"yt-dlp": "2026.12.6", "streamlink": "7.0.0", "ffmpeg": "7.1"}

MakeWorker = Callable[..., Awaitable[CaptureWorker]]


class FakePipeline:
    def __init__(self, chunks: int | None = None, interval: float = 0.02) -> None:
        self.chunks = chunks
        self.interval = interval
        self.first_sample_at: datetime | None = None
        self.source_bytes = 0
        self.errors: deque[str] = deque(["fake: died"])
        self.started = False
        self.stopped = asyncio.Event()

    async def start(self) -> None:
        self.started = True

    async def read_chunk(self, stall_seconds: float) -> bytes:
        if self.stopped.is_set() or self.chunks == 0:
            return b""
        try:
            await asyncio.wait_for(self.stopped.wait(), self.interval)
            return b""
        except TimeoutError:
            pass
        if self.chunks is not None:
            self.chunks -= 1
        if self.first_sample_at is None:
            self.first_sample_at = datetime.now(UTC)
        return b"\0" * CHUNK_BYTES

    async def take_frames(self, start_ms: int, end_ms: int) -> list[CapturedFrame]:
        return [CapturedFrame(start_ms, "scheduled", b"jpeg")] if start_ms % 20_000 == 0 else []

    def exit_codes(self) -> list[int | None]:
        return [0, 0]

    async def stop(self) -> None:
        self.stopped.set()


class SceneCutPipeline(FakePipeline):
    async def take_frames(self, start_ms: int, end_ms: int) -> list[CapturedFrame]:
        return [CapturedFrame(start_ms + 1_500, "scene_change", b"jpeg")]


class SilentPipeline(FakePipeline):
    async def read_chunk(self, stall_seconds: float) -> bytes:
        raise TimeoutError


class Pipelines:
    kind: type[FakePipeline] = FakePipeline

    def __init__(self, *plans: int | None) -> None:
        self.plans = list(plans)
        self.made: list[FakePipeline] = []

    def __call__(self, stream: Any) -> FakePipeline:
        plan = self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]
        pipeline = self.kind(plan)
        self.made.append(pipeline)
        return pipeline


class ScenePipelines(Pipelines):
    kind = SceneCutPipeline


async def eventually(check: Callable[[], Awaitable[bool]], within: float = 10.0) -> None:
    for _ in range(int(within / 0.05)):
        if await check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"condition not met within {within} s")


async def add_stream(
    engine: AsyncEngine,
    stream_id: str = "yt:4t4AQ15yj1M",
    platform: str = "youtube",
    url: str = "https://www.youtube.com/watch?v=4t4AQ15yj1M",
    status: str = "live",
    broadcast_started_at: datetime | None = None,
) -> uuid.UUID:
    pk = uuid7()
    async with engine.begin() as conn:
        await conn.execute(
            insert(Stream).values(
                id=pk,
                stream_id=stream_id,
                platform=platform,
                url=url,
                status=status,
                broadcast_started_at=broadcast_started_at,
            )
        )
    return pk


def request(
    stream_id: str = "yt:4t4AQ15yj1M",
    media_url: str = "https://www.youtube.com/watch?v=4t4AQ15yj1M",
    request_id: str | None = None,
    broadcast_started_at: datetime | None = None,
) -> CaptureRequested:
    return CaptureRequested(
        request_id=request_id or str(uuid7()),
        stream_id=stream_id,
        media_url=media_url,
        broadcast_started_at=broadcast_started_at,
    )


async def sessions(engine: AsyncEngine) -> list[CaptureSession]:
    async with AsyncSession(engine) as db:
        return list(await db.scalars(select(CaptureSession).order_by(CaptureSession.started_at)))


async def follow(engine: AsyncEngine, pk: uuid.UUID) -> uuid.UUID:
    user = uuid7()
    async with engine.begin() as conn:
        await conn.execute(insert(User).values(id=user))
        await conn.execute(insert(Follow).values(user_id=user, stream_id=pk))
    return user


async def unfollow(engine: AsyncEngine, user: uuid.UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(delete(Follow).where(Follow.user_id == user))


async def stream_status(engine: AsyncEngine, pk: uuid.UUID) -> str:
    async with AsyncSession(engine) as db:
        stream = await db.get(Stream, pk)
        assert stream is not None
        return stream.status


async def segments(redis: Any) -> list[tuple[str, MediaSegment]]:
    return [
        (fields[b"id"].decode(), MediaSegment.model_validate_json(fields[b"data"]))
        for _, fields in await redis.xrange(CAPTURE_SEGMENT)
    ]


async def ended(redis: Any) -> list[tuple[str, CaptureEnded]]:
    return [
        (fields[b"id"].decode(), CaptureEnded.model_validate_json(fields[b"data"]))
        for _, fields in await redis.xrange(CAPTURE_ENDED)
    ]


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
def broadcast_start() -> datetime:
    return datetime.now(UTC) - timedelta(hours=1)


def offset_from(pipeline: FakePipeline, broadcast_start: datetime) -> float:
    assert pipeline.first_sample_at is not None
    return (pipeline.first_sample_at - broadcast_start).total_seconds()


@pytest.fixture
async def make_worker(
    settings: Settings, database: AsyncEngine, redis: Any
) -> AsyncIterator[MakeWorker]:
    workers: list[CaptureWorker] = []
    async with create_s3_client(settings.storage) as s3:

        async def make(
            pipelines: Pipelines | None = None, live: bool = True, **kwargs: Any
        ) -> CaptureWorker:
            async def check_live(stream: Any) -> bool:
                return live

            worker = CaptureWorker(
                settings,
                database,
                redis,
                s3,
                pipelines=pipelines or Pipelines(None),
                check_live=check_live,
                backoff=(0.0,),
                versions=VERSIONS,
                **kwargs,
            )
            workers.append(worker)
            return worker

        yield make
        for worker in workers:
            await worker.shutdown()


async def test_a_request_starts_a_capture_that_publishes_live_segments(
    make_worker: MakeWorker,
    database: AsyncEngine,
    redis: Any,
    settings: Settings,
    broadcast_start: datetime,
) -> None:
    pk = await add_stream(database, broadcast_started_at=broadcast_start)
    pipelines = Pipelines(None)
    worker = await make_worker(pipelines)
    msg = request(broadcast_started_at=broadcast_start)

    await worker.handle_request(msg)
    await eventually(lambda: _count(redis, 5))

    [session] = await sessions(database)
    assert session.source == "server"
    assert session.request_id == msg.request_id
    assert session.tool_versions == VERSIONS
    assert uuid.UUID(session.id).version == 7
    assert session.ended_at is None
    offset = session.stream_time_offset
    assert offset == offset_from(pipelines.made[0], broadcast_start)
    published = (await segments(redis))[:5]
    assert [msg_id for msg_id, _ in published] == [
        f"yt:4t4AQ15yj1M:{session.id}:{n}" for n in range(5)
    ]
    assert [seg.stream_time for _, seg in published] == [offset + n * 5.0 for n in range(5)]
    first = published[0][1]
    assert first.source == "server"
    assert first.audio.uri == f"s3://{settings.storage.bucket}/live/{pk}/{session.id}/audio/0.wav"
    assert first.audio.duration == 5.0
    assert first.frames is not None
    assert [(f.stream_time, f.reason) for f in first.frames] == [(offset, "scheduled")]
    assert first.frames[0].uri.endswith(
        f"/live/{pk}/{session.id}/frames/{round(offset * 1000)}.jpg"
    )
    assert published[4][1].frames is not None
    assert [f.stream_time for f in published[4][1].frames] == [offset + 20.0]
    assert all(seg.frames is None for _, seg in published[1:4])


async def test_scene_frames_are_published_on_the_segment_that_contains_them(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any, broadcast_start: datetime
) -> None:
    await add_stream(database, broadcast_started_at=broadcast_start)
    worker = await make_worker(ScenePipelines(2))
    await worker.handle_request(request(broadcast_started_at=broadcast_start))
    await eventually(lambda: _count(redis, 2))

    published = [seg for _, seg in await segments(redis)][:2]
    for seg in published:
        assert seg.frames is not None
        [frame] = seg.frames
        assert (frame.reason, frame.stream_time) == ("scene_change", seg.stream_time + 1.5)


async def _count(redis: Any, n: int) -> bool:
    return len(await segments(redis)) >= n


async def _ended_count(redis: Any, n: int) -> bool:
    return len(await ended(redis)) >= n


async def test_a_redelivered_request_starts_one_capture(
    make_worker: MakeWorker, database: AsyncEngine
) -> None:
    await add_stream(database)
    pipelines = Pipelines(None)
    worker = await make_worker(pipelines)
    msg = request()

    await asyncio.gather(worker.handle_request(msg), worker.handle_request(msg))
    await worker.handle_request(msg)

    assert len(await sessions(database)) == 1
    assert len(pipelines.made) == 1


async def test_a_request_id_already_handled_is_ignored_after_its_session_ended(
    make_worker: MakeWorker, database: AsyncEngine
) -> None:
    await add_stream(database)
    pipelines = Pipelines(None)
    worker = await make_worker(pipelines)
    msg = request()
    await worker.handle_request(msg)
    await worker.shutdown()

    with capture_logs() as logs:
        await worker.handle_request(msg)

    assert [s.ended_reason for s in await sessions(database)] == ["worker_lost"]
    assert len(pipelines.made) == 1
    assert any(entry["event"] == "capture.request_duplicate" for entry in logs)

    await worker.handle_request(request())
    assert len(await sessions(database)) == 2


async def test_a_request_for_an_unknown_platform_is_logged_and_skipped(
    make_worker: MakeWorker, database: AsyncEngine
) -> None:
    await add_stream(database, stream_id="replay:x:r1", platform="replay", url="file")
    worker = await make_worker()

    with capture_logs() as logs:
        await worker.handle_request(request(stream_id="replay:x:r1", media_url="file"))

    assert await sessions(database) == []
    assert {"event": "bus.unknown_value", "field": "platform", "value": "replay"} in [
        {k: entry.get(k) for k in ("event", "field", "value")} for entry in logs
    ]


async def test_the_kill_switch_stops_running_captures_and_refuses_new_ones(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any
) -> None:
    pk = await add_stream(database)
    worker = await make_worker()
    await worker.handle_request(request())
    await eventually(lambda: _count(redis, 2))

    await set_switch(redis, "youtube", "off")
    await worker.tick()

    [session] = await sessions(database)
    assert session.ended_reason == "kill_switch"
    assert session.last_seq is not None
    assert await stream_status(database, pk) == "capture_disabled"
    assert worker.captures == {}
    [(msg_id, capture_ended)] = await ended(redis)
    assert msg_id == f"yt:4t4AQ15yj1M:{session.id}:ended"
    assert capture_ended.reason == "kill_switch"
    assert capture_ended.last_seq == session.last_seq

    other = await add_stream(database, stream_id="yt:otherVideo1", status="live")
    await worker.handle_request(request(stream_id="yt:otherVideo1"))
    await worker.tick()
    assert len(await sessions(database)) == 1
    assert await stream_status(database, other) == "capture_disabled"


async def add_browser_session(engine: AsyncEngine, stream_pk: uuid.UUID) -> str:
    session_id = str(uuid7())
    async with engine.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id=session_id,
                stream_id=stream_pk,
                source="extension",
                last_heartbeat_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        )
    return session_id


async def test_a_browser_session_is_neither_ended_nor_captured_over(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any
) -> None:
    pk = await add_stream(database)
    await follow(database, pk)
    browser_session = await add_browser_session(database, pk)
    worker = await make_worker()

    await worker.tick()
    await worker.handle_request(request())
    await worker.tick()

    [session] = await sessions(database)
    assert (session.id, session.ended_at) == (browser_session, None)
    assert worker.captures == {}
    assert await ended(redis) == []


async def test_a_switched_off_platform_leaves_a_stream_a_browser_is_capturing_live(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any
) -> None:
    pk = await add_stream(database)
    await follow(database, pk)
    await add_browser_session(database, pk)
    worker = await make_worker()
    await set_switch(redis, "youtube", "off")

    await worker.handle_request(request())
    await worker.tick()

    assert await stream_status(database, pk) == "live"


async def test_a_dead_pipeline_restarts_as_a_new_session(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any
) -> None:
    await add_stream(database)
    worker = await make_worker(Pipelines(2, None))

    await worker.handle_request(request())
    await eventually(lambda: _count(redis, 4))

    first, second = await sessions(database)
    assert (first.ended_reason, first.last_seq) == ("pipeline_error", 1)
    assert second.ended_at is None
    assert second.request_id is None
    published = await segments(redis)
    assert [(s.capture_id, s.seq) for _, s in published[:4]] == [
        (first.id, 0),
        (first.id, 1),
        (second.id, 0),
        (second.id, 1),
    ]
    assert [(e.capture_id, e.reason) for _, e in await ended(redis)] == [
        (first.id, "pipeline_error")
    ]
    assert 0 <= first.stream_time_offset < second.stream_time_offset < 30


async def test_the_stored_broadcast_start_wins_over_the_one_in_the_request(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any, broadcast_start: datetime
) -> None:
    await add_stream(database, broadcast_started_at=broadcast_start)
    pipelines = Pipelines(None)
    worker = await make_worker(pipelines)

    await worker.handle_request(request(broadcast_started_at=None))
    await eventually(lambda: _count(redis, 1))

    [session] = await sessions(database)
    assert session.stream_time_offset == offset_from(pipelines.made[0], broadcast_start)


async def test_a_source_that_sends_nothing_ends_the_session_with_a_reason(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any
) -> None:
    await add_stream(database)

    class Silent(Pipelines):
        def __call__(self, stream: Any) -> FakePipeline:
            pipeline = SilentPipeline()
            self.made.append(pipeline)
            return pipeline

    worker = await make_worker(Silent(None))
    with capture_logs() as logs:
        await worker.handle_request(request())
        await eventually(lambda: _ended_count(redis, 1))

    [no_audio, *_] = [e for e in logs if e["event"] == "capture.no_audio"]
    assert no_audio["reason"] == "source sent no data"
    assert (await sessions(database))[0].ended_reason == "pipeline_error"


async def test_five_deaths_in_ten_minutes_mark_the_stream_error(
    make_worker: MakeWorker, database: AsyncEngine
) -> None:
    pk = await add_stream(database)
    worker = await make_worker(Pipelines(0))

    await worker.handle_request(request())
    await eventually(lambda: _no_captures(worker))

    assert [s.ended_reason for s in await sessions(database)] == ["pipeline_error"] * 5
    assert await stream_status(database, pk) == "error"


async def _no_captures(worker: CaptureWorker) -> bool:
    return not worker.captures


async def test_a_broadcast_that_ended_ends_the_stream(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any
) -> None:
    pk = await add_stream(database)
    worker = await make_worker(Pipelines(1), live=False)

    await worker.handle_request(request())
    await eventually(lambda: _no_captures(worker))

    [session] = await sessions(database)
    assert (session.ended_reason, session.last_seq) == ("stream_ended", 0)
    assert await stream_status(database, pk) == "ended"
    assert [e.reason for _, e in await ended(redis)] == ["stream_ended"]


async def test_the_stream_reads_ended_by_the_time_capture_ended_is_published(
    make_worker: MakeWorker, database: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    pk = await add_stream(database)
    seen: list[str] = []

    async def record(*args: Any, **kwargs: Any) -> None:
        seen.append(await stream_status(database, pk))

    monkeypatch.setattr(live_module, "publish_capture_ended", record)
    worker = await make_worker(Pipelines(1), live=False)

    await worker.handle_request(request())
    await eventually(lambda: _no_captures(worker))

    assert seen == ["ended"]


async def test_lost_sessions_are_ended_and_live_streams_resume(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any
) -> None:
    pk = await add_stream(database, url="https://www.youtube.com/@LofiGirl/live")
    lost_id = str(uuid7())
    async with database.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id=lost_id,
                stream_id=pk,
                source="server",
                last_seq=41,
                last_heartbeat_at=datetime.now(UTC) - timedelta(seconds=31),
            )
        )
    await follow(database, pk)
    pipelines = Pipelines(None)
    worker = await make_worker(pipelines)

    await worker.tick()

    lost, resumed = await sessions(database)
    assert (lost.id, lost.ended_reason, lost.last_seq) == (lost_id, "worker_lost", 41)
    assert resumed.ended_at is None
    assert [(e.capture_id, e.reason, e.last_seq) for _, e in await ended(redis)] == [
        (lost_id, "worker_lost", 41)
    ]
    assert len(pipelines.made) == 1
    assert worker.captures[pk].stream.media_url == "https://www.youtube.com/watch?v=4t4AQ15yj1M"


async def test_a_fresh_session_is_not_taken_over(
    make_worker: MakeWorker, database: AsyncEngine
) -> None:
    pk = await add_stream(database)
    async with database.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id="elsewhere",
                stream_id=pk,
                source="server",
                last_heartbeat_at=datetime.now(UTC) - timedelta(seconds=5),
            )
        )
    worker = await make_worker()

    await worker.handle_request(request())
    await worker.tick()

    [session] = await sessions(database)
    assert session.id == "elsewhere" and session.ended_at is None
    assert worker.captures == {}


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_capture_stops_once_the_last_follower_leaves_and_a_new_follow_restarts_it(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any
) -> None:
    pk = await add_stream(database)
    other = await add_stream(database, stream_id="yt:otherVideo1")
    user = await follow(database, pk)
    await follow(database, other)
    clock = Clock()
    worker = await make_worker(clock=clock)
    first_request = request()
    await worker.handle_request(first_request)
    await worker.handle_request(request(stream_id="yt:otherVideo1"))
    await eventually(lambda: _count(redis, 4))

    await unfollow(database, user)
    await worker.tick()
    clock.now += 44
    await worker.tick()
    assert set(worker.captures) == {pk, other}

    clock.now += 1
    await worker.tick()

    assert set(worker.captures) == {other}
    by_stream = {s.stream_id: s for s in await sessions(database)}
    stopped = by_stream[pk]
    assert stopped.ended_reason == "no_followers"
    assert stopped.last_seq is not None
    assert by_stream[other].ended_at is None
    assert [(e.capture_id, e.reason, e.last_seq) for _, e in await ended(redis)] == [
        (stopped.id, "no_followers", stopped.last_seq)
    ]
    assert await stream_status(database, pk) == "live"

    await worker.tick()
    await worker.handle_request(first_request)
    assert len(await sessions(database)) == 2

    await follow(database, pk)
    await worker.tick()

    assert set(worker.captures) == {pk, other}
    assert len(await sessions(database)) == 3


async def test_a_quick_refollow_or_a_second_follower_keeps_the_capture(
    make_worker: MakeWorker, database: AsyncEngine
) -> None:
    pk = await add_stream(database)
    first = await follow(database, pk)
    second = await follow(database, pk)
    clock = Clock()
    worker = await make_worker(clock=clock)
    await worker.handle_request(request())

    await unfollow(database, first)
    await worker.tick()
    clock.now += 600
    await worker.tick()
    assert set(worker.captures) == {pk}

    await unfollow(database, second)
    await worker.tick()
    clock.now += 30
    again = await follow(database, pk)
    await worker.tick()
    await unfollow(database, again)
    clock.now += 30
    await worker.tick()

    [session] = await sessions(database)
    assert session.ended_at is None
    assert set(worker.captures) == {pk}


async def test_a_restarted_worker_leaves_a_stream_nobody_follows(
    make_worker: MakeWorker, database: AsyncEngine
) -> None:
    pk = await add_stream(database)
    user = await follow(database, pk)
    first = await make_worker()
    await first.handle_request(request())
    await first.shutdown()
    await unfollow(database, user)

    second = await make_worker()
    await second.tick()

    assert second.captures == {}
    assert [s.ended_reason for s in await sessions(database)] == ["worker_lost"]


async def test_heartbeats_record_progress(
    make_worker: MakeWorker, database: AsyncEngine, redis: Any
) -> None:
    await add_stream(database)
    worker = await make_worker()
    await worker.handle_request(request())
    await eventually(lambda: _count(redis, 3))
    [before] = await sessions(database)

    await worker.tick()

    [after] = await sessions(database)
    assert after.last_seq is not None and after.last_seq >= 2
    assert before.last_heartbeat_at is not None and after.last_heartbeat_at is not None
    assert after.last_heartbeat_at > before.last_heartbeat_at


@pytest.fixture
def local_hls(streamlink: None, tmp_path: Path) -> Iterator[Callable[..., str]]:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    encoders: list[subprocess.Popen[bytes]] = []

    def start(seconds: float, cuts: bool = False) -> str:
        video = "testsrc=size=320x180:rate=10"
        if cuts:
            video += ",geq=lum='if(lt(mod(T,8),4),40,215)':cb=128:cr=128"
        encoders.append(
            subprocess.Popen(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-re",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                    "-f", "lavfi", "-i", video,
                    "-t", str(seconds), "-c:v", "libx264", "-g", "10", "-c:a", "aac",
                    "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
                    "-hls_playlist_type", "event", str(tmp_path / "live.m3u8"),
                ]
            )
        )  # fmt: skip
        return f"http://127.0.0.1:{server.server_address[1]}/live.m3u8"

    yield start
    for encoder in encoders:
        encoder.kill()
        encoder.wait()
    server.shutdown()


async def _playlist_ready(url: str) -> bool:
    return not await asyncio.to_thread(_missing, url)


def _missing(url: str) -> bool:
    try:
        urllib.request.urlopen(url, timeout=1).close()
    except OSError:
        return True
    return False


async def test_a_local_hls_stream_is_captured_until_it_ends(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    local_hls: Callable[..., str],
) -> None:
    # Capture joins at the live edge, so a slow start on a busy machine eats into the length.
    url = local_hls(28)
    await eventually(lambda: _playlist_ready(url))
    pk = await add_stream(database, stream_id="hls:0123456789abcdef", platform="hls", url=url)
    async with create_s3_client(settings.storage) as s3:
        worker = CaptureWorker(
            settings, database, redis, s3, pipelines=make_pipeline, check_live=broadcast_live
        )
        await worker.handle_request(request(stream_id="hls:0123456789abcdef", media_url=url))
        await eventually(lambda: _no_captures(worker), within=60)

    [session] = await sessions(database)
    assert session.ended_reason == "stream_ended"
    offset = session.stream_time_offset
    assert 0 <= offset < 30
    assert await stream_status(database, pk) == "ended"
    published = [seg for _, seg in await segments(redis)]
    assert len(published) >= 3
    assert [seg.seq for seg in published] == list(range(len(published)))
    assert [seg.stream_time for seg in published] == [
        offset + n * 5.0 for n in range(len(published))
    ]
    assert all(seg.audio.duration == 5.0 for seg in published[:-1])
    assert published[0].frames is not None
    assert len(published[0].frames) == 1
    assert offset <= published[0].frames[0].stream_time < offset + 1.0
    async with create_s3_client(settings.storage) as s3:
        listed = await s3.list_objects_v2(Bucket=settings.storage.bucket)
    keys = {obj["Key"] for obj in listed["Contents"]}
    assert f"live/{pk}/{session.id}/audio/0.wav" in keys
    assert any(key.startswith(f"live/{pk}/{session.id}/frames/") for key in keys)
    assert [(e.capture_id, e.reason, e.last_seq) for _, e in await ended(redis)] == [
        (session.id, "stream_ended", len(published) - 1)
    ]


async def test_a_local_hls_stream_with_cuts_publishes_scene_change_frames(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    local_hls: Callable[..., str],
) -> None:
    url = local_hls(22, cuts=True)
    await eventually(lambda: _playlist_ready(url))
    await add_stream(database, stream_id="hls:0123456789abcdef", platform="hls", url=url)
    async with create_s3_client(settings.storage) as s3:
        worker = CaptureWorker(
            settings, database, redis, s3, pipelines=make_pipeline, check_live=broadcast_live
        )
        await worker.handle_request(request(stream_id="hls:0123456789abcdef", media_url=url))
        await eventually(lambda: _no_captures(worker), within=60)

    published = [seg for _, seg in await segments(redis)]
    frames = [(seg, f) for seg in published for f in seg.frames or []]
    scenes = [(seg, f) for seg, f in frames if f.reason == "scene_change"]
    assert len(scenes) >= 3
    for seg, frame in scenes:
        assert seg.stream_time <= frame.stream_time < seg.stream_time + 5.0
    times = [f.stream_time for _, f in scenes]
    assert all(2.0 <= b - a <= 6.0 for a, b in itertools.pairwise(times))
    scheduled = [f.stream_time for _, f in frames if f.reason == "scheduled"]
    assert all(abs(s - t) >= 2.0 for s in scheduled for t in times)


async def test_the_kill_switch_stops_a_real_pipeline(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    local_hls: Callable[..., str],
) -> None:
    url = local_hls(120)
    await eventually(lambda: _playlist_ready(url))
    pk = await add_stream(database, stream_id="hls:0123456789abcdef", platform="hls", url=url)
    async with create_s3_client(settings.storage) as s3:
        worker = CaptureWorker(
            settings, database, redis, s3, pipelines=make_pipeline, check_live=broadcast_live
        )
        await worker.handle_request(request(stream_id="hls:0123456789abcdef", media_url=url))
        await eventually(lambda: _count(redis, 1), within=30)
        pipeline = worker.captures[pk].pipeline
        assert pipeline is not None

        await set_switch(redis, "hls", "off")
        started = asyncio.get_running_loop().time()
        await worker.tick()
        stopped_in = asyncio.get_running_loop().time() - started

    assert stopped_in < 10
    assert all(code is not None for code in pipeline.exit_codes())
    [session] = await sessions(database)
    assert session.ended_reason == "kill_switch"
    assert await stream_status(database, pk) == "capture_disabled"
