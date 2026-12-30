import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_capture.cli import SYNTH_NAME
from stakeout_capture.cli import main as capture_main
from stakeout_capture.ffmpeg import FfmpegMissingError, require_ffmpeg
from stakeout_capture.pipeline import wav_bytes
from stakeout_capture.record import record_replay_set
from stakeout_capture.replay import play_replay
from stakeout_contracts import ChatReplayMessage, ChatReplayWindow, ChatWindow
from stakeout_perception.chat.manager import ChatManager, StreamRef
from stakeout_perception.chat.model import ChatSource
from stakeout_perception.chat.stats import WindowMessage
from stakeout_perception.chat.windows import WindowAccumulator
from stakeout_perception.chat.worker import consume_chat
from stakeout_shared.bus import CHAT_REPLAY, PERCEPTION_CHAT, dlq_stream, publish, read_history
from stakeout_shared.db import CaptureSession, Stream, uuid7
from stakeout_shared.db import ChatWindow as ChatWindowRow
from stakeout_shared.redis import create_redis
from stakeout_shared.segments import SegmentFrame, publish_segment
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client
from stakeout_testing.support import EPOCH, ManualClock

pytestmark = pytest.mark.integration

STREAM_ID = "replay:set:r1"
OFFSET = 3_019_990.0


@pytest.fixture(scope="module")
def ffmpeg() -> None:
    try:
        require_ffmpeg()
    except FfmpegMissingError as exc:
        if os.environ.get("CI"):
            pytest.fail(str(exc), pytrace=False)
        pytest.skip(str(exc))


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
async def consuming(
    database: AsyncEngine, settings: Settings, bucket: str, redis: Redis
) -> AsyncIterator[None]:
    stop = asyncio.Event()

    def factory(ref: StreamRef) -> ChatSource | None:
        return None

    async with create_s3_client(settings.storage) as s3:
        manager = ChatManager(settings, database, redis, s3, ManualClock(EPOCH), factory)
        worker = asyncio.create_task(consume_chat(redis, manager, settings, stop, "test"))
        yield
        stop.set()
        await asyncio.wait_for(worker, 10)
        await manager.close()


async def add_replay_stream(engine: AsyncEngine, stream_id: str = STREAM_ID) -> uuid.UUID:
    pk = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            insert(Stream).values(
                id=pk, stream_id=stream_id, platform="replay", url="synthetic:x", status="live"
            )
        )
    return pk


def window(
    start: int, texts: list[str], *, available: bool = True, stream_id: str = STREAM_ID
) -> ChatReplayWindow:
    return ChatReplayWindow(
        stream_id=stream_id,
        window_start=start,
        window_end=start + 10,
        chat_available=available,
        messages=[
            ChatReplayMessage(stream_time=start + 1.0 + i, author_hash=f"a{i}", text=text)
            for i, text in enumerate(texts)
        ],
    )


async def send(redis: Redis, settings: Settings, message: ChatReplayWindow) -> None:
    await publish(
        redis,
        CHAT_REPLAY,
        "ChatReplayWindow",
        f"{message.stream_id}:chat:{message.window_start}",
        message,
        settings.bus,
    )


async def stored(engine: AsyncEngine, stream_id: str) -> list[Any]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(ChatWindowRow)
            .join(Stream, Stream.id == ChatWindowRow.stream_id)
            .where(Stream.stream_id == stream_id)
            .order_by(ChatWindowRow.window_start)
        )
        return list(rows)


async def eventually[T](produce: Callable[[], Any], done: Callable[[T], bool]) -> T:
    async with asyncio.timeout(20):
        while True:
            value: T = await produce()
            if done(value):
                return value
            await asyncio.sleep(0.05)


async def stored_count(engine: AsyncEngine, stream_id: str, count: int) -> list[Any]:
    return await eventually(lambda: stored(engine, stream_id), lambda rows: len(rows) >= count)


@pytest.mark.usefixtures("consuming")
async def test_a_replay_window_becomes_a_replay_chat_window_row(
    database: AsyncEngine, redis: Redis, settings: Settings
) -> None:
    await add_replay_stream(database)
    await send(redis, settings, window(20, ["lol lol", "wow"]))

    (row,) = await stored_count(database, STREAM_ID, 1)

    assert (row.window_start, row.window_end, row.source) == (20, 30, "replay")
    assert (row.chat_available, row.message_count, row.unique_authors) == (True, 2, 2)
    assert row.top_tokens[0] == {"token": "lol", "count": 2}
    [published] = await read_history(redis, PERCEPTION_CHAT, ChatWindow)
    assert (published.stream_id, published.window_start, published.source) == (
        STREAM_ID,
        20,
        "replay",
    )


@pytest.mark.usefixtures("consuming")
async def test_a_redelivered_window_makes_no_second_row_and_republishes_the_stored_one(
    database: AsyncEngine, redis: Redis, settings: Settings
) -> None:
    await add_replay_stream(database)
    await send(redis, settings, window(0, ["first", "delivery"]))
    await stored_count(database, STREAM_ID, 1)
    await send(redis, settings, window(0, ["something", "else", "entirely"]))
    await eventually(
        lambda: read_history(redis, PERCEPTION_CHAT, ChatWindow), lambda msgs: len(msgs) == 2
    )

    (row,) = await stored(database, STREAM_ID)
    assert row.message_count == 2
    first, second = await read_history(redis, PERCEPTION_CHAT, ChatWindow)
    assert first == second
    assert second.message_count == 2
    assert await redis.xlen(dlq_stream("perception")) == 0


@pytest.mark.usefixtures("consuming")
async def test_a_window_of_a_set_without_chat_is_stored_unavailable(
    database: AsyncEngine, redis: Redis, settings: Settings
) -> None:
    await add_replay_stream(database)
    await send(redis, settings, window(10, [], available=False))

    (row,) = await stored_count(database, STREAM_ID, 1)

    assert (row.chat_available, row.message_count, row.unique_authors, row.source) == (
        False,
        0,
        0,
        "replay",
    )


@pytest.mark.usefixtures("consuming")
async def test_replayed_windows_count_the_people_of_the_last_minute_once(
    database: AsyncEngine, redis: Redis, settings: Settings
) -> None:
    await add_replay_stream(database)
    for i in range(7):
        await send(redis, settings, window(i * 10, ["hi"] * (3 if i == 6 else 2)))
    await send(redis, settings, window(50, ["someone", "else", "again", "now"]))
    published: list[ChatWindow] = await eventually(
        lambda: read_history(redis, PERCEPTION_CHAT, ChatWindow), lambda msgs: len(msgs) == 8
    )

    rows = await stored(database, STREAM_ID)
    assert [r.people_60s for r in rows] == [None] * 5 + [2, 3]
    assert [r.people_20m for r in rows] == [None] * 7
    assert published[-1] == published[5]
    assert await redis.xlen(dlq_stream("perception")) == 0


async def add_recorded_stream(engine: AsyncEngine) -> uuid.UUID:
    pk = uuid7()
    async with engine.begin() as conn:
        await conn.execute(
            insert(Stream).values(
                id=pk,
                stream_id="yt:rec12345678",
                platform="youtube",
                url="https://www.youtube.com/watch?v=rec12345678",
                status="live",
                broadcast_started_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
        await conn.execute(
            insert(CaptureSession).values(
                id="cap1",
                stream_id=pk,
                source="server",
                stream_time_offset=OFFSET,
                last_seq=11,
                ended_at=func.now(),
                ended_reason="stream_ended",
            )
        )
    return pk


async def capture_audio(settings: Settings, redis: Redis, pk: uuid.UUID, chunks: int) -> None:
    async with create_s3_client(settings.storage) as s3:
        for seq in range(chunks):
            await publish_segment(
                redis,
                s3,
                bucket=settings.storage.bucket,
                bus=settings.bus,
                stream_id="yt:rec12345678",
                source="server",
                capture_id="cap1",
                seq=seq,
                stream_time=OFFSET + seq * 5.0,
                audio=wav_bytes(bytes(160_000)),
                frames=[SegmentFrame(OFFSET + seq * 5.0, "scheduled", b"j")] if seq == 0 else [],
                stream_pk=pk,
            )


LIVE_OFFSETS = [1.0, 3.0, 12.0, 14.5, 15.0, 41.0, 44.0, 59.5]


def live_line(index: int, relative: float) -> dict[str, Any]:
    return {
        "id": f"m{index}",
        "stream_time": OFFSET + relative,
        "sent_at": "2026-12-01T00:00:00+00:00",
        "author_hash": f"viewer{index % 3}",
        "text": f"loooool pog {index}" if index % 2 else "hype hype train",
        "emotes": [":pog:"] if index % 2 else [],
    }


async def put_live_chat(settings: Settings, pk: uuid.UUID, lines: list[dict[str, Any]]) -> None:
    by_minute: dict[int, list[dict[str, Any]]] = {}
    for line in lines:
        by_minute.setdefault(int(line["stream_time"] // 60), []).append(line)
    async with create_s3_client(settings.storage) as s3:
        for minute, group in by_minute.items():
            body = "".join(json.dumps(line) + "\n" for line in group)
            await s3.put_object(
                Bucket=settings.storage.bucket,
                Key=f"live/{pk}/chat/{minute}.jsonl",
                Body=body.encode(),
            )


def live_windows(lines: list[dict[str, Any]]) -> dict[int, Any]:
    accumulator = WindowAccumulator(OFFSET)
    for line in lines:
        accumulator.add(
            WindowMessage(
                line["stream_time"], line["author_hash"], line["text"], tuple(line["emotes"])
            )
        )
    closed = accumulator.close_ready(OFFSET + 60 + 25)
    return {int(w.window_start - OFFSET): w for w in closed}


@pytest.mark.usefixtures("consuming")
async def test_a_recorded_streams_chat_replays_into_the_same_chat_windows(
    database: AsyncEngine, redis: Redis, settings: Settings, bucket: str, tmp_path: Path
) -> None:
    pk = await add_recorded_stream(database)
    await capture_audio(settings, redis, pk, 12)
    lines = [live_line(i, r) for i, r in enumerate(LIVE_OFFSETS)]
    assert len({int(line["stream_time"] // 60) for line in lines}) == 2
    await put_live_chat(settings, pk, lines)
    expected = live_windows(lines)

    set_dir = await record_replay_set(settings, pk, "rec", tmp_path)
    stream_id = await play_replay(set_dir, settings, run_id="r1", pace="fast")

    rows = await stored_count(database, stream_id, 6)
    assert [row.window_start for row in rows] == [0, 10, 20, 30, 40, 50]
    for row in rows:
        live = expected[row.window_start]
        assert row.chat_available is True
        assert row.source == "replay"
        assert row.message_count == live.stats.message_count
        assert row.unique_authors == live.stats.unique_authors
        assert row.emote_count == live.stats.emote_count
        assert row.top_emotes == live.stats.top_emotes
        assert row.top_tokens == live.stats.top_tokens
        assert [s["text"] for s in row.sample] == [s["text"] for s in live.stats.sample]
    assert [row.message_count for row in rows] == [2, 3, 0, 0, 2, 1]


@pytest.mark.usefixtures("consuming")
async def test_a_set_without_chat_plays_with_every_window_unavailable(
    database: AsyncEngine, redis: Redis, settings: Settings, bucket: str, tmp_path: Path
) -> None:
    pk = await add_recorded_stream(database)
    await capture_audio(settings, redis, pk, 12)
    set_dir = await record_replay_set(settings, pk, "nochat", tmp_path)

    stream_id = await play_replay(set_dir, settings, run_id="r2", pace="fast")

    rows = await stored_count(database, stream_id, 6)
    assert len(rows) == 6
    assert {(r.chat_available, r.message_count, r.source) for r in rows} == {(False, 0, "replay")}


@pytest.mark.usefixtures("consuming")
async def test_the_synthetic_set_plays_with_chat_and_bursts_at_its_scene_cuts(
    ffmpeg: None, database: AsyncEngine, settings: Settings, bucket: str, tmp_path: Path
) -> None:
    assert capture_main(["--replays-dir", str(tmp_path), "synth"]) == 0

    stream_id = await play_replay(tmp_path / SYNTH_NAME, settings, run_id="syn", pace="fast")

    rows = await stored_count(database, stream_id, 6)
    assert [r.window_start for r in rows] == [0, 10, 20, 30, 40, 50]
    assert all(r.chat_available and r.source == "replay" for r in rows)
    counts = [r.message_count for r in rows]
    assert counts[0] <= 3 and counts[3] <= 3
    assert counts[2] >= 5 * max(counts[0], counts[3])
    assert counts[4] >= 5 * max(counts[0], counts[3])
