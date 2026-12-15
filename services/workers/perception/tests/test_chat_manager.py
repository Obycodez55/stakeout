import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_perception.chat.manager import ChatManager, StreamNotRegisteredError, StreamRef
from stakeout_perception.chat.model import ChatEvent, ChatSource
from stakeout_shared.db import CaptureSession, Stream
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client, create_s3_client
from stakeout_testing.support import EPOCH, ManualClock, wait_until

pytestmark = pytest.mark.integration


class IdleSource:
    name = "youtube"

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def events(self) -> AsyncIterator[ChatEvent]:
        self.started.set()
        await asyncio.Event().wait()
        return
        yield


class Factory:
    def __init__(self) -> None:
        self.built: list[StreamRef] = []
        self.sources: dict[str, IdleSource] = {}

    def __call__(self, ref: StreamRef) -> ChatSource | None:
        if ref.platform != "youtube":
            return None
        self.built.append(ref)
        return self.sources.setdefault(ref.stream_id, IdleSource())


@pytest.fixture
async def s3(settings: Settings, bucket: str) -> AsyncIterator[S3Client]:
    async with create_s3_client(settings.storage) as client:
        yield client


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(EPOCH + timedelta(seconds=100))


@pytest.fixture
def factory() -> Factory:
    return Factory()


@pytest.fixture
async def manager(
    database: AsyncEngine, settings: Settings, s3: S3Client, clock: ManualClock, factory: Factory
) -> AsyncIterator[ChatManager]:
    redis = create_redis(settings.redis)
    chat = ChatManager(settings, database, redis, s3, clock, factory)
    yield chat
    await chat.close()
    await redis.aclose()


async def add_stream(
    engine: AsyncEngine, platform: str = "youtube", broadcast: bool = True, name: str = "abc"
) -> uuid.UUID:
    pk = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            insert(Stream).values(
                id=pk,
                stream_id=f"yt:{name}",
                platform=platform,
                url="https://x",
                status="live",
                broadcast_started_at=EPOCH if broadcast else None,
            )
        )
    return pk


async def open_session(engine: AsyncEngine, pk: uuid.UUID, source: str = "server") -> str:
    session_id = uuid.uuid4().hex
    async with engine.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id=session_id, stream_id=pk, source=source, started_at=EPOCH
            )
        )
    return session_id


async def end_session(engine: AsyncEngine, session_id: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(CaptureSession).where(CaptureSession.id == session_id).values(ended_at=EPOCH)
        )


async def test_one_task_runs_per_stream_however_many_requests_arrive(
    database: AsyncEngine, manager: ChatManager, factory: Factory
) -> None:
    pk = await add_stream(database)
    await open_session(database, pk)
    await manager.ensure("yt:abc")
    await manager.ensure("yt:abc")
    await wait_until(
        lambda: "yt:abc" in factory.sources and factory.sources["yt:abc"].started.is_set()
    )
    assert len(factory.built) == 1
    assert list(manager.running) == ["yt:abc"]


async def test_a_stream_nobody_registered_is_left_for_a_retry(manager: ChatManager) -> None:
    with pytest.raises(StreamNotRegisteredError):
        await manager.ensure("yt:nope")


async def test_a_platform_without_live_chat_starts_nothing(
    database: AsyncEngine, manager: ChatManager
) -> None:
    await add_stream(database, platform="hls", name="hls")
    await manager.ensure("yt:hls")
    assert manager.running == {}


async def test_startup_opens_chat_for_every_stream_with_an_open_session(
    database: AsyncEngine, manager: ChatManager, factory: Factory
) -> None:
    live = await add_stream(database, name="live")
    done = await add_stream(database, name="done")
    await open_session(database, live)
    await end_session(database, await open_session(database, done))
    await manager.recover()
    assert list(manager.running) == ["yt:live"]


async def test_chat_waits_for_an_anchor_before_reading(
    database: AsyncEngine, manager: ChatManager, factory: Factory
) -> None:
    pk = await add_stream(database, broadcast=False)
    await manager.ensure("yt:abc")
    await asyncio.sleep(0.1)
    assert not factory.sources["yt:abc"].started.is_set()
    await open_session(database, pk)
    await wait_until(lambda: factory.sources["yt:abc"].started.is_set())


async def test_a_stream_with_an_open_session_never_stops(
    database: AsyncEngine, manager: ChatManager, clock: ManualClock
) -> None:
    pk = await add_stream(database)
    await open_session(database, pk)
    await manager.ensure("yt:abc")
    clock.advance(600)
    await manager.check()
    assert list(manager.running) == ["yt:abc"]


async def test_chat_stops_after_sixty_seconds_without_an_open_session(
    database: AsyncEngine, manager: ChatManager, clock: ManualClock
) -> None:
    pk = await add_stream(database)
    session = await open_session(database, pk)
    await manager.ensure("yt:abc")
    await end_session(database, session)
    clock.advance(59)
    await manager.check()
    assert list(manager.running) == ["yt:abc"]
    clock.advance(2)
    await manager.check()
    assert manager.running == {}


async def test_a_capture_restart_inside_the_grace_keeps_chat(
    database: AsyncEngine, manager: ChatManager, clock: ManualClock
) -> None:
    pk = await add_stream(database)
    session = await open_session(database, pk)
    await manager.ensure("yt:abc")
    await end_session(database, session)
    clock.advance(40)
    await manager.check()
    await open_session(database, pk)
    clock.advance(40)
    await manager.check()
    assert list(manager.running) == ["yt:abc"]


async def test_a_request_without_a_session_yet_gets_the_same_grace(
    database: AsyncEngine, manager: ChatManager, clock: ManualClock
) -> None:
    await add_stream(database)
    await manager.ensure("yt:abc")
    clock.advance(30)
    await manager.check()
    assert list(manager.running) == ["yt:abc"]
    clock.advance(31)
    await manager.check()
    assert manager.running == {}
