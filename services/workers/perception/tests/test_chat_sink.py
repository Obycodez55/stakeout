import uuid
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import ChatWindow
from stakeout_perception.chat.sink import ChatWindowSink, chat_window_message_id
from stakeout_perception.chat.stats import WindowMessage, window_stats
from stakeout_perception.chat.windows import ClosedWindow
from stakeout_shared.bus import PERCEPTION_CHAT, read_history
from stakeout_shared.db import ChatWindow as ChatWindowRow
from stakeout_shared.db import Stream
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings

pytestmark = pytest.mark.integration

STREAM_ID = "yt:abc123"


def closed(start: int, texts: list[str], available: bool = True) -> ClosedWindow:
    stats = window_stats([WindowMessage(start + 1.0, f"a{i}", t) for i, t in enumerate(texts)])
    return ClosedWindow(start, start + 10, available, stats)


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
async def stream_pk(database: AsyncEngine) -> uuid.UUID:
    pk = uuid.uuid4()
    async with database.begin() as conn:
        await conn.execute(
            insert(Stream).values(
                id=pk, stream_id=STREAM_ID, platform="youtube", url="https://x", status="live"
            )
        )
    return pk


async def rows(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return await conn.scalar(select(func.count()).select_from(ChatWindowRow)) or 0


async def test_a_window_is_stored_and_published(
    database: AsyncEngine, redis: Redis, settings: Settings, stream_pk: uuid.UUID
) -> None:
    sink = ChatWindowSink(database, redis, settings.bus)
    await sink.write(stream_pk, STREAM_ID, "youtube", closed(120, ["lol", "wow lol"]))
    [message] = await read_history(redis, PERCEPTION_CHAT, ChatWindow)
    assert message.stream_id == STREAM_ID
    assert (message.window_start, message.window_end) == (120, 130)
    assert message.message_count == 2
    assert message.top_tokens[0].token == "lol"
    assert message.source == "youtube"
    assert await rows(database) == 1


async def test_a_redelivered_window_makes_no_second_row_and_republishes_the_stored_one(
    database: AsyncEngine, redis: Redis, settings: Settings, stream_pk: uuid.UUID
) -> None:
    sink = ChatWindowSink(database, redis, settings.bus)
    await sink.write(stream_pk, STREAM_ID, "youtube", closed(120, ["first"]))
    await sink.write(stream_pk, STREAM_ID, "youtube", closed(120, ["second", "other"]))
    assert await rows(database) == 1
    first, second = await read_history(redis, PERCEPTION_CHAT, ChatWindow)
    assert first == second
    assert second.message_count == 1
    entries = await redis.xrange(PERCEPTION_CHAT) or []
    assert {fields[b"id"] for _, fields in entries if fields} == {
        chat_window_message_id(STREAM_ID, 120).encode()
    }


async def test_an_unavailable_window_keeps_its_flag(
    database: AsyncEngine, redis: Redis, settings: Settings, stream_pk: uuid.UUID
) -> None:
    sink = ChatWindowSink(database, redis, settings.bus)
    await sink.write(stream_pk, STREAM_ID, "youtube", closed(0, [], available=False))
    [message] = await read_history(redis, PERCEPTION_CHAT, ChatWindow)
    assert not message.chat_available


async def test_the_people_counts_are_stored_and_published_when_there_are_any(
    database: AsyncEngine, redis: Redis, settings: Settings, stream_pk: uuid.UUID
) -> None:
    sink = ChatWindowSink(database, redis, settings.bus)
    await sink.write(stream_pk, STREAM_ID, "youtube", closed(0, ["lol"]))
    await sink.write(
        stream_pk, STREAM_ID, "youtube", replace(closed(10, ["lol"]), people_60s=9, people_20m=40)
    )
    without, with_counts = await read_history(redis, PERCEPTION_CHAT, ChatWindow)
    assert (with_counts.people_60s, with_counts.people_20m) == (9, 40)
    assert (without.people_60s, without.people_20m) == (None, None)
    entries = await redis.xrange(PERCEPTION_CHAT) or []
    assert [b"people_" in fields[b"data"] for _, fields in entries if fields] == [False, True]
    async with database.connect() as conn:
        stored = await conn.execute(
            select(ChatWindowRow.people_60s, ChatWindowRow.people_20m).order_by(
                ChatWindowRow.window_start
            )
        )
        assert [tuple(r) for r in stored] == [(None, None), (9, 40)]


async def test_people_counts_of_replays_no_longer_playing_are_dropped(
    database: AsyncEngine, redis: Redis, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    monkeypatch.setattr("stakeout_perception.chat.sink.time.monotonic", lambda: now)
    sink = ChatWindowSink(database, redis, settings.bus)
    first = sink._people("replay:a:1")
    now = 3599.0
    assert sink._people("replay:a:1") is first
    now = 7198.0
    sink._people("replay:b:1")
    assert set(sink._replay_people) == {"replay:a:1", "replay:b:1"}
    now = 7199.0
    sink._people("replay:b:1")
    assert set(sink._replay_people) == {"replay:b:1"}


def test_the_message_id_is_stream_and_window_start() -> None:
    assert chat_window_message_id("yt:abc123", 120) == "yt:abc123:chat:120"
