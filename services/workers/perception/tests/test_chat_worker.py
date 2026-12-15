import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import CaptureEnded, CaptureRequested
from stakeout_perception.chat.manager import ChatManager, StreamRef
from stakeout_perception.chat.model import ChatEvent, ChatSource, ChatStatus
from stakeout_perception.chat.worker import chat_source_factory, consume_chat
from stakeout_shared.bus import CAPTURE_ENDED, CAPTURE_REQUESTED, dlq_stream, publish
from stakeout_shared.db import CaptureSession, Stream
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import ChatSettings, Settings
from stakeout_shared.storage import create_s3_client
from stakeout_testing.support import EPOCH, ManualClock, wait_until

pytestmark = pytest.mark.integration


class IdleSource:
    name = "youtube"

    async def events(self) -> AsyncIterator[ChatEvent]:
        await asyncio.Event().wait()
        return
        yield


async def add_stream(engine: AsyncEngine, stream_id: str, platform: str) -> uuid.UUID:
    pk = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            insert(Stream).values(
                id=pk,
                stream_id=stream_id,
                platform=platform,
                url="https://x",
                status="live",
                broadcast_started_at=EPOCH,
            )
        )
        await conn.execute(
            insert(CaptureSession).values(
                id=uuid.uuid4().hex, stream_id=pk, source="server", started_at=EPOCH
            )
        )
    return pk


type Running = tuple[Redis, ChatManager, list[StreamRef]]


@pytest.fixture
async def running(database: AsyncEngine, settings: Settings, bucket: str) -> AsyncIterator[Running]:
    redis = create_redis(settings.redis)
    stop = asyncio.Event()
    built: list[StreamRef] = []

    def factory(ref: StreamRef) -> ChatSource | None:
        if ref.platform != "youtube":
            return None
        built.append(ref)
        return IdleSource()

    async with create_s3_client(settings.storage) as s3:
        manager = ChatManager(settings, database, redis, s3, ManualClock(EPOCH), factory)
        worker = asyncio.create_task(consume_chat(redis, manager, settings, stop, "test"))
        yield redis, manager, built
        stop.set()
        await asyncio.wait_for(worker, 10)
        await manager.close()
    await redis.aclose()


def requested(stream_id: str, request_id: str = "r1") -> CaptureRequested:
    return CaptureRequested(request_id=request_id, stream_id=stream_id, media_url="https://m")


async def test_a_capture_request_starts_one_chat_task_even_when_redelivered(
    database: AsyncEngine, settings: Settings, running: Running
) -> None:
    redis, manager, built = running
    await add_stream(database, "yt:abc", "youtube")
    await publish(
        redis, CAPTURE_REQUESTED, "CaptureRequested", "r1", requested("yt:abc"), settings.bus
    )
    await publish(
        redis, CAPTURE_REQUESTED, "CaptureRequested", "r1", requested("yt:abc"), settings.bus
    )
    await publish(
        redis, CAPTURE_REQUESTED, "CaptureRequested", "r2", requested("yt:abc", "r2"), settings.bus
    )
    await wait_until(lambda: len(manager.running) == 1)
    await asyncio.sleep(0.3)
    assert len(built) == 1


async def test_a_platform_without_chat_is_acked_not_dead_lettered(
    database: AsyncEngine, settings: Settings, running: Running
) -> None:
    redis, manager, _ = running
    await add_stream(database, "hls:abc", "hls")
    await publish(
        redis, CAPTURE_REQUESTED, "CaptureRequested", "r1", requested("hls:abc"), settings.bus
    )
    await asyncio.sleep(0.5)
    assert manager.running == {}
    assert await redis.xlen(dlq_stream("perception")) == 0
    pending = await redis.xpending(CAPTURE_REQUESTED, "perception-chat")
    assert pending["pending"] == 0


async def test_a_capture_ended_message_is_acked(settings: Settings, running: Running) -> None:
    redis, _, _ = running
    ended = CaptureEnded(stream_id="yt:abc", capture_id="c1", reason="stream_ended")
    await publish(redis, CAPTURE_ENDED, "CaptureEnded", "c1", ended, settings.bus)
    await asyncio.sleep(0.5)
    pending = await redis.xpending(CAPTURE_ENDED, "perception-chat")
    assert pending["pending"] == 0


async def test_a_youtube_stream_without_an_api_key_is_unavailable(settings: Settings) -> None:
    clock = ManualClock(EPOCH + timedelta(seconds=1))
    async with httpx.AsyncClient() as http:
        no_key = settings.model_copy(update={"chat": ChatSettings()})
        factory = chat_source_factory(no_key, http, clock)
        ref = StreamRef(uuid.uuid4(), "yt:abc", "youtube")
        source = factory(ref)
        assert source is not None
        assert [e async for e in source.events()] == [ChatStatus(False, "no_api_key")]
        assert factory(StreamRef(uuid.uuid4(), "hls:x", "hls")) is None
