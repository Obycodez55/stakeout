import asyncio
import json
import os
import shutil
import struct
import subprocess
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import uvicorn
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from structlog.testing import capture_logs
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from stakeout_api import browser_capture, ingest
from stakeout_api.app import create_app
from stakeout_contracts import CaptureEnded, MediaSegment
from stakeout_shared.auth import mint_token
from stakeout_shared.bus import CAPTURE_ENDED, CAPTURE_SEGMENT
from stakeout_shared.capture_switch import set_switch
from stakeout_shared.db import Browser, CaptureSession, Follow, Stream, User
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database", "bucket")]

FULL = 80_000


@pytest.fixture(scope="session", autouse=True)
def _ffmpeg() -> None:
    if shutil.which("ffmpeg") is None:
        if os.environ.get("CI"):
            pytest.fail("ffmpeg isn't installed", pytrace=False)
        pytest.skip("ffmpeg isn't installed")


def opus(samples: int = FULL, *, channels: int = 1, bitrate: str = "24k") -> bytes:
    command = [
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
        "-af", f"atrim=end_sample={samples}", "-ac", str(channels),
        "-c:a", "libopus", "-b:a", bitrate, "-f", "ogg", "pipe:1",
    ]  # fmt: skip
    return subprocess.run(command, capture_output=True, check=True).stdout


def silence(seconds: int) -> bytes:
    """Far more sound than its size suggests."""
    command = [
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
        "-t", str(seconds), "-c:a", "libopus", "-b:a", "6k", "-frame_duration", "120",
        "-f", "ogg", "pipe:1",
    ]  # fmt: skip
    return subprocess.run(command, capture_output=True, check=True).stdout


@pytest.fixture(scope="module")
def chunk() -> bytes:
    return opus()


def audio(capture_id: str, seq: int, data: bytes, samples: int = FULL) -> bytes:
    return struct.pack(">B16sII", 1, uuid.UUID(capture_id).bytes, seq, samples) + data


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
async def server(settings: Settings) -> AsyncIterator[str]:
    config = uvicorn.Config(
        create_app(settings), host="127.0.0.1", port=0, log_config=None, ws_max_size=128 * 1024
    )
    running = uvicorn.Server(config)
    task = asyncio.create_task(running.serve())
    while not running.started:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    port = running.servers[0].sockets[0].getsockname()[1]
    yield f"127.0.0.1:{port}"
    running.should_exit = True
    await task


class Watcher:
    def __init__(self, user: uuid.UUID, browser: uuid.UUID, settings: Settings) -> None:
        self.user = user
        self.browser = browser
        self.settings = settings

    def token(self, ttl: float = 600, now: datetime | None = None) -> str:
        assert self.settings.auth.jwt_secret is not None
        return mint_token(
            self.settings.auth.jwt_secret,
            self.user,
            timedelta(seconds=ttl),
            now=now,
            browser=self.browser,
        )


async def new_watcher(database: AsyncEngine, settings: Settings) -> Watcher:
    async with database.begin() as conn:
        user = (await conn.execute(insert(User).returning(User.id))).scalar_one()
        browser = (
            await conn.execute(
                insert(Browser)
                .values(user_id=user, name="Chrome", key_hash=uuid.uuid4().hex)
                .returning(Browser.id)
            )
        ).scalar_one()
    return Watcher(user, browser, settings)


@pytest.fixture
async def watcher(database: AsyncEngine, settings: Settings) -> Watcher:
    return await new_watcher(database, settings)


async def new_stream(database: AsyncEngine, *followers: Watcher, **values: Any) -> Stream:
    name = uuid.uuid4().hex[:11]
    row = {
        "stream_id": f"yt:{name}",
        "platform": "youtube",
        "url": f"https://www.youtube.com/watch?v={name}",
        "status": "live",
        **values,
    }
    async with AsyncSession(database, expire_on_commit=False) as db, db.begin():
        stream = Stream(**row)
        db.add(stream)
        await db.flush()
        for follower in followers:
            db.add(Follow(user_id=follower.user, stream_id=stream.id))
    return stream


async def receive(ws: ClientConnection) -> dict[str, Any]:
    async with asyncio.timeout(10):
        message: dict[str, Any] = json.loads(await ws.recv())
    return message


async def say(ws: ClientConnection, **message: Any) -> dict[str, Any]:
    await ws.send(json.dumps(message))
    return await receive(ws)


async def closed(ws: ClientConnection) -> int:
    async with asyncio.timeout(10):
        with pytest.raises(ConnectionClosed):
            while True:
                await ws.recv()
    assert ws.close_code is not None
    return ws.close_code


async def signed_in(server: str, watcher: Watcher, **token: Any) -> ClientConnection:
    ws = await connect(f"ws://{server}/v1/ingest")
    assert (await say(ws, type="auth", token=watcher.token(**token)))["type"] == "ready"
    return ws


async def watching(server: str, watcher: Watcher, stream: Stream) -> tuple[ClientConnection, str]:
    ws = await signed_in(server, watcher)
    reply = await say(ws, type="start", stream_id=stream.stream_id)
    assert reply["type"] == "capture", reply
    assert reply["stream_id"] == stream.stream_id
    return ws, reply["capture_id"]


async def send(ws: ClientConnection, message: bytes) -> dict[str, Any]:
    await ws.send(message)
    return await receive(ws)


def reason(reply: dict[str, Any]) -> str:
    assert reply["type"] == "refused", reply
    return str(reply["reason"])


async def published(redis: Any) -> list[MediaSegment]:
    entries = await redis.xrange(CAPTURE_SEGMENT)
    return [MediaSegment.model_validate_json(fields[b"data"]) for _, fields in entries]


async def ended(redis: Any) -> list[CaptureEnded]:
    entries = await redis.xrange(CAPTURE_ENDED)
    return [CaptureEnded.model_validate_json(fields[b"data"]) for _, fields in entries]


async def session_row(database: AsyncEngine, capture_id: str) -> Any:
    async with database.connect() as conn:
        query = select(CaptureSession.__table__).where(CaptureSession.id == capture_id)
        return (await conn.execute(query)).one()


async def end_session(database: AsyncEngine, capture_id: str) -> None:
    async with database.begin() as conn:
        await conn.execute(
            update(CaptureSession)
            .where(CaptureSession.id == capture_id)
            .values(ended_at=datetime.now(UTC), ended_reason="worker_lost")
        )


# --- tokens ---


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "AUTH_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(ingest, "CHECK_SECONDS", 0.2)


async def test_a_token_must_arrive_in_time(server: str, quick: None) -> None:
    async with connect(f"ws://{server}/v1/ingest") as ws:
        assert await closed(ws) == 4001


@pytest.mark.parametrize("first", ["not json", '{"type": "start", "stream_id": "yt:x"}', b"\1\2"])
async def test_nothing_is_done_before_a_token(server: str, first: str | bytes) -> None:
    async with connect(f"ws://{server}/v1/ingest") as ws:
        await ws.send(first)
        assert await closed(ws) == 4001


async def test_only_a_live_browser_token_is_accepted(
    server: str, watcher: Watcher, settings: Settings
) -> None:
    assert settings.auth.jwt_secret is not None
    web_token = mint_token(settings.auth.jwt_secret, watcher.user, timedelta(minutes=5))
    expired = watcher.token(ttl=60, now=datetime.now(UTC) - timedelta(minutes=5))

    for token in (web_token, expired, "nonsense"):
        async with connect(f"ws://{server}/v1/ingest") as ws:
            await ws.send(json.dumps({"type": "auth", "token": token}))
            assert await closed(ws) == 4001


async def test_the_token_from_the_browsers_endpoint_works_and_is_never_logged(
    server: str, watcher: Watcher, settings: Settings
) -> None:
    web = mint_token(
        settings.auth.jwt_secret,  # type: ignore[arg-type]
        watcher.user,
        timedelta(minutes=5),
    )
    with capture_logs() as logs:
        async with AsyncClient(base_url=f"http://{server}") as client:
            headers = {"Authorization": f"Bearer {web}"}
            key = (await client.post("/v1/browsers", json={"name": "x"}, headers=headers)).json()[
                "key"
            ]
            token = (await client.post("/v1/browsers/token", json={"key": key})).json()["token"]
        async with connect(f"ws://{server}/v1/ingest") as ws:
            assert (await say(ws, type="auth", token=token))["type"] == "ready"

    assert token not in str(logs)
    assert key not in str(logs)


async def test_the_connection_closes_when_its_token_expires(server: str, watcher: Watcher) -> None:
    ws = await signed_in(server, watcher, ttl=2)

    assert await closed(ws) == 4002


async def test_a_newer_token_keeps_the_connection_open(server: str, watcher: Watcher) -> None:
    ws = await signed_in(server, watcher, ttl=2)

    reply = await say(ws, type="auth", token=watcher.token(ttl=600))
    await asyncio.sleep(2.2)

    assert reply["type"] == "ready"
    expires = datetime.fromisoformat(reply["expires_at"])
    assert expires > datetime.now(UTC) + timedelta(minutes=9)
    assert reason(await say(ws, type="start", stream_id="yt:nothing")) == "unknown_stream"
    await ws.close()


async def test_another_browsers_token_cant_renew(
    server: str, watcher: Watcher, database: AsyncEngine, settings: Settings
) -> None:
    ws = await signed_in(server, watcher)
    other = await new_watcher(database, settings)

    await ws.send(json.dumps({"type": "auth", "token": other.token()}))

    assert await closed(ws) == 4001


def test_connections_are_checked_at_least_once_a_minute() -> None:
    assert ingest.CHECK_SECONDS <= 60


async def test_disconnecting_in_settings_closes_the_connection(
    server: str, watcher: Watcher, settings: Settings, quick: None
) -> None:
    ws = await signed_in(server, watcher)
    web = mint_token(
        settings.auth.jwt_secret,  # type: ignore[arg-type]
        watcher.user,
        timedelta(minutes=5),
    )

    async with AsyncClient(base_url=f"http://{server}") as client:
        response = await client.delete(
            f"/v1/browsers/{watcher.browser}", headers={"Authorization": f"Bearer {web}"}
        )

    assert response.status_code == 204
    assert await closed(ws) == 4003
    again = await connect(f"ws://{server}/v1/ingest")
    await again.send(json.dumps({"type": "auth", "token": watcher.token()}))
    assert await closed(again) == 4003


async def test_a_second_connection_of_a_browser_replaces_the_first(
    server: str, watcher: Watcher, quick: None
) -> None:
    first = await signed_in(server, watcher)
    second = await signed_in(server, watcher)

    assert await closed(first) == 4004
    assert reason(await say(second, type="start", stream_id="yt:nothing")) == "unknown_stream"
    await second.close()


# --- sessions ---


async def test_a_followed_stream_gets_a_browser_session(
    server: str, watcher: Watcher, database: AsyncEngine
) -> None:
    stream = await new_stream(database, watcher, status="capture_disabled")

    ws, capture_id = await watching(server, watcher, stream)
    again = await say(ws, type="start", stream_id=stream.stream_id)

    row = await session_row(database, capture_id)
    assert (row.source, row.browser_id, row.ended_at) == ("extension", watcher.browser, None)
    assert again["capture_id"] == capture_id
    async with database.connect() as conn:
        assert await conn.scalar(select(Stream.status).where(Stream.id == stream.id)) == "live"
    await ws.close()


async def test_a_session_is_refused_with_the_reason(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis
) -> None:
    unfollowed = await new_stream(database)
    over = await new_stream(database, watcher, status="ended")
    replayed = await new_stream(database, watcher, platform="replay")
    held = await new_stream(database, watcher)
    async with database.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(id=str(uuid.uuid4()), stream_id=held.id, source="server")
        )
    ws = await signed_in(server, watcher)

    async def refusal(stream_id: str) -> str:
        return reason(await say(ws, type="start", stream_id=stream_id))

    assert await refusal("yt:unheard-of") == "unknown_stream"
    assert await refusal(replayed.stream_id) == "unknown_stream"
    assert await refusal(unfollowed.stream_id) == "not_following"
    assert await refusal(over.stream_id) == "stream_ended"
    assert await refusal(held.stream_id) == "already_watched"
    await set_switch(redis, "browser", "off")
    assert await refusal(held.stream_id) == "capture_disabled"
    await ws.close()


async def test_two_browsers_racing_for_a_stream_get_one_session(
    database: AsyncEngine, settings: Settings, redis: Redis
) -> None:
    watchers = [await new_watcher(database, settings) for _ in range(2)]
    stream = await new_stream(database, *watchers)

    results = await asyncio.gather(
        *(
            browser_capture.open_browser_session(
                database, redis, settings.capture, w.user, w.browser, stream.stream_id
            )
            for w in watchers
        ),
        return_exceptions=True,
    )

    (won,) = [r for r in results if isinstance(r, str)]
    (lost,) = [r for r in results if isinstance(r, browser_capture.Refused)]
    assert lost.reason == "already_watched"
    async with database.connect() as conn:
        assert list(await conn.scalars(select(CaptureSession.id))) == [won]


async def test_stopping_ends_the_session(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, chunk: bytes
) -> None:
    stream = await new_stream(database, watcher)
    ws, capture_id = await watching(server, watcher, stream)
    await send(ws, audio(capture_id, 0, chunk))

    reply = await say(ws, type="stop", capture_id=capture_id)
    again = await say(ws, type="stop", capture_id=capture_id)

    assert (
        reply == again == {"type": "ended", "capture_id": capture_id, "reason": "browser_stopped"}
    )
    row = await session_row(database, capture_id)
    assert (row.ended_reason, row.last_seq) == ("browser_stopped", 0)
    (message,) = await ended(redis)
    assert (message.capture_id, message.last_seq, message.reason) == (
        capture_id,
        0,
        "browser_stopped",
    )
    assert reason(await say(ws, type="stop", capture_id=str(uuid.uuid4()))) == "unknown_session"
    await ws.close()


async def test_switching_browser_capture_off_ends_its_session(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, quick: None
) -> None:
    stream = await new_stream(database, watcher)
    ws, capture_id = await watching(server, watcher, stream)

    await set_switch(redis, "browser", "off")

    assert await receive(ws) == {"type": "ended", "capture_id": capture_id, "reason": "kill_switch"}
    assert [m.reason for m in await ended(redis)] == ["kill_switch"]
    await ws.close()


async def test_a_platform_switch_leaves_browsers_watching(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, chunk: bytes
) -> None:
    stream = await new_stream(database, watcher)
    await set_switch(redis, "youtube", "off")

    ws, capture_id = await watching(server, watcher, stream)

    assert (await send(ws, audio(capture_id, 0, chunk)))["type"] == "ack"
    await ws.close()


# --- chunks ---


async def test_a_chunk_is_published_as_the_wav_consumers_read(
    server: str,
    watcher: Watcher,
    database: AsyncEngine,
    redis: Redis,
    settings: Settings,
    chunk: bytes,
) -> None:
    stream = await new_stream(
        database, watcher, broadcast_started_at=datetime.now(UTC) - timedelta(seconds=100)
    )
    ws, capture_id = await watching(server, watcher, stream)

    assert await send(ws, audio(capture_id, 0, chunk)) == {
        "type": "ack",
        "capture_id": capture_id,
        "seq": 0,
    }

    (segment,) = await published(redis)
    assert (segment.stream_id, segment.source, segment.capture_id, segment.seq) == (
        stream.stream_id,
        "extension",
        capture_id,
        0,
    )
    assert segment.stream_time == pytest.approx(95, abs=3)
    assert (segment.audio.codec, segment.audio.sample_rate, segment.audio.duration) == (
        "pcm_s16le",
        16_000,
        5.0,
    )
    bucket, key = segment.audio.uri.removeprefix("s3://").split("/", 1)
    assert key == f"live/{stream.id}/{capture_id}/audio/0.wav"
    async with create_s3_client(settings.storage) as s3:
        body = (await s3.get_object(Bucket=bucket, Key=key))["Body"]
        assert len(await body.read()) == 44 + FULL * 2
    row = await session_row(database, capture_id)
    assert row.last_seq == 0
    assert row.last_heartbeat_at is not None
    assert row.stream_time_offset == segment.stream_time
    await ws.close()


async def test_seq_places_the_sound_and_repeats_are_harmless(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, chunk: bytes
) -> None:
    stream = await new_stream(
        database, watcher, broadcast_started_at=datetime.now(UTC) - timedelta(seconds=1000)
    )
    ws, capture_id = await watching(server, watcher, stream)

    await send(ws, audio(capture_id, 0, chunk))
    await time_passes(database, stream, 40)
    for seq in (0, 2, 1, 2):
        assert (await send(ws, audio(capture_id, seq, chunk)))["seq"] == seq
    await ws.close()
    again = await signed_in(server, watcher)
    assert (await send(again, audio(capture_id, 1, chunk)))["type"] == "ack"
    assert (await send(again, audio(capture_id, 7, chunk)))["type"] == "ack"

    segments = await published(redis)
    first = segments[0].stream_time
    assert [s.stream_time - first for s in segments] == pytest.approx([0, 10, 5, 35])
    # consumers wait for every seq below the one they hold
    assert [s.seq for s in segments] == [0, 1, 2, 3]
    assert (await session_row(database, capture_id)).last_seq == 3
    await again.close()


async def test_a_chunk_is_not_acknowledged_until_it_is_published(
    server: str,
    watcher: Watcher,
    database: AsyncEngine,
    redis: Redis,
    chunk: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = await new_stream(database, watcher)
    ws, capture_id = await watching(server, watcher, stream)

    async def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("storage is down")

    monkeypatch.setattr(browser_capture, "publish_segment", fail)
    await ws.send(audio(capture_id, 0, chunk))
    assert await closed(ws) == 1011

    monkeypatch.undo()
    again = await signed_in(server, watcher)
    assert (await send(again, audio(capture_id, 0, chunk)))["type"] == "ack"
    assert [s.seq for s in await published(redis)] == [0]
    await again.close()


async def test_a_replaced_sessions_chunks_are_refused(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, chunk: bytes
) -> None:
    stream = await new_stream(database, watcher)
    ws, capture_id = await watching(server, watcher, stream)
    await send(ws, audio(capture_id, 0, chunk))

    await end_session(database, capture_id)
    assert reason(await send(ws, audio(capture_id, 1, chunk))) == "session_ended"
    async with database.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id=str(uuid.uuid4()), stream_id=stream.id, source="server"
            )
        )
    refused = await send(ws, audio(capture_id, 2, chunk))

    assert refused == {"type": "refused", "reason": "replaced", "capture_id": capture_id, "seq": 2}
    # one already published is still answered as published
    assert (await send(ws, audio(capture_id, 0, chunk)))["type"] == "ack"
    assert len(await published(redis)) == 1
    await ws.close()


async def test_another_browsers_session_is_refused(
    server: str,
    watcher: Watcher,
    database: AsyncEngine,
    settings: Settings,
    redis: Redis,
    chunk: bytes,
) -> None:
    stream = await new_stream(database, watcher)
    owner, capture_id = await watching(server, watcher, stream)
    other = await signed_in(server, await new_watcher(database, settings))

    assert reason(await send(other, audio(capture_id, 0, chunk))) == "unknown_session"
    assert reason(await send(other, audio(str(uuid.uuid4()), 0, chunk))) == "unknown_session"
    assert reason(await say(other, type="stop", capture_id=capture_id)) == "unknown_session"
    assert await published(redis) == []
    await owner.close()
    await other.close()


async def test_bad_chunks_are_refused_and_leave_no_hole(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, chunk: bytes
) -> None:
    stream = await new_stream(database, watcher)
    ws, capture_id = await watching(server, watcher, stream)
    minutes_of_silence = silence(150)
    assert len(minutes_of_silence) < 65_536
    bad = {
        "too_large": [chunk + bytes(65_536)],
        "undecodable": [b"not audio", chunk[:60], opus(channels=2), b"OggS" + bytes(200)],
        "wrong_length": [opus(40_000), opus(96_000), minutes_of_silence, chunk[:5_000]],
    }

    for expected, payloads in bad.items():
        for payload in payloads:
            assert reason(await send(ws, audio(capture_id, 0, payload))) == expected
    assert reason(await send(ws, audio(capture_id, 0, chunk, samples=FULL + 1))) == "wrong_length"
    assert reason(await send(ws, audio(capture_id, 0, chunk, samples=0))) == "wrong_length"
    assert reason(await send(ws, b"\x02" + audio(capture_id, 0, chunk)[1:])) == "bad_message"
    assert reason(await send(ws, b"\x01short")) == "bad_message"
    assert reason(await say(ws, type="from the future")) == "bad_message"
    assert await published(redis) == []

    assert (await send(ws, audio(capture_id, 1, opus(40_000), samples=40_000)))["type"] == "ack"
    (segment,) = await published(redis)
    assert (segment.seq, segment.audio.duration) == (0, 2.5)
    await ws.close()


async def test_a_message_far_over_the_limit_closes_the_connection(
    server: str, watcher: Watcher
) -> None:
    ws = await signed_in(server, watcher)

    await ws.send(bytes(200 * 1024))

    assert await closed(ws) == 1009


# --- time ---


async def time_passes(database: AsyncEngine, stream: Stream, seconds: float) -> None:
    """Moves the stream's clock on, as if the browser had been sending all along."""
    ago = timedelta(seconds=seconds)
    async with database.begin() as conn:
        await conn.execute(
            update(Stream)
            .where(Stream.id == stream.id)
            .values(broadcast_started_at=Stream.broadcast_started_at - ago)
        )
        await conn.execute(
            update(CaptureSession)
            .where(CaptureSession.stream_id == stream.id)
            .values(started_at=CaptureSession.started_at - ago)
        )


async def ingest_state(database: AsyncEngine, redis: Any, capture_id: str) -> Any:
    row = await session_row(database, capture_id)
    return (
        row.last_seq,
        row.stream_time_offset,
        row.last_heartbeat_at,
        await redis.hgetall(f"stakeout:ingest:{capture_id}:numbers"),
        await redis.smembers(f"stakeout:ingest:{capture_id}:published"),
    )


LARGEST_SEQ = 2**32 - 1


@pytest.mark.parametrize("seq", [100, LARGEST_SEQ])
async def test_a_chunk_ahead_of_the_clock_is_refused_and_leaves_no_trace(
    server: str,
    watcher: Watcher,
    database: AsyncEngine,
    redis: Redis,
    chunk: bytes,
    seq: int,
) -> None:
    stream = await new_stream(database, watcher)
    ws, capture_id = await watching(server, watcher, stream)
    await send(ws, audio(capture_id, 0, chunk))
    before = await ingest_state(database, redis, capture_id)

    refused = await send(ws, audio(capture_id, seq, chunk))

    assert reason(refused) == "ahead_of_clock"
    assert await ingest_state(database, redis, capture_id) == before
    assert (await send(ws, audio(capture_id, 1, chunk)))["type"] == "ack"
    assert [s.seq for s in await published(redis)] == [0, 1]
    await say(ws, type="stop", capture_id=capture_id)
    await time_passes(database, stream, 30)
    reply = await say(ws, type="start", stream_id=stream.stream_id)
    assert (await send(ws, audio(reply["capture_id"], 0, chunk)))["type"] == "ack"
    await ws.close()


async def test_a_first_chunk_that_arrived_late_doesnt_get_the_rest_refused(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, chunk: bytes
) -> None:
    stream = await new_stream(
        database, watcher, broadcast_started_at=datetime.now(UTC) - timedelta(seconds=1000)
    )
    ws, capture_id = await watching(server, watcher, stream)
    await send(ws, audio(capture_id, 0, chunk))

    # ends 50 s ahead, then 75 s ahead
    assert (await send(ws, audio(capture_id, 10, chunk)))["type"] == "ack"
    assert reason(await send(ws, audio(capture_id, 15, chunk))) == "ahead_of_clock"
    await ws.close()


async def test_the_largest_seq_can_be_the_first_chunk(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, chunk: bytes
) -> None:
    stream = await new_stream(
        database, watcher, broadcast_started_at=datetime.now(UTC) - timedelta(seconds=100)
    )
    ws, first = await watching(server, watcher, stream)

    assert (await send(ws, audio(first, LARGEST_SEQ, chunk)))["type"] == "ack"
    assert reason(await send(ws, audio(first, 0, chunk))) == "before_start"
    await say(ws, type="stop", capture_id=first)
    await time_passes(database, stream, 30)
    reply = await say(ws, type="start", stream_id=stream.stream_id)
    assert (await send(ws, audio(reply["capture_id"], 0, chunk)))["type"] == "ack"

    assert [s.stream_time for s in await published(redis)] == pytest.approx([95, 125], abs=3)
    await ws.close()


async def ended_session(
    database: AsyncEngine, stream: Stream, *, offset: float, last_seq: int
) -> None:
    async with database.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id=str(uuid.uuid4()),
                stream_id=stream.id,
                source="server",
                stream_time_offset=offset,
                last_seq=last_seq,
                ended_at=datetime.now(UTC),
            )
        )


async def test_sound_before_the_last_sessions_end_is_dropped(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, chunk: bytes
) -> None:
    stream = await new_stream(
        database, watcher, broadcast_started_at=datetime.now(UTC) - timedelta(seconds=100)
    )
    # ends at 102 s, about 7 s after the browser's first chunk starts
    await ended_session(database, stream, offset=92, last_seq=1)
    ws, capture_id = await watching(server, watcher, stream)

    assert reason(await send(ws, audio(capture_id, 0, chunk))) == "before_start"
    await time_passes(database, stream, 10)
    assert (await send(ws, audio(capture_id, 1, chunk)))["type"] == "ack"
    assert (await send(ws, audio(capture_id, 2, chunk)))["type"] == "ack"

    cut, whole = await published(redis)
    assert (cut.seq, cut.stream_time) == (0, 102)
    assert 0 < cut.audio.duration < 5
    assert (whole.seq, whole.audio.duration) == (1, 5.0)
    assert whole.stream_time == pytest.approx(cut.stream_time + cut.audio.duration, abs=0.01)
    await ws.close()


async def test_a_stream_with_no_known_start_counts_from_its_first_session_of_either_kind(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, chunk: bytes
) -> None:
    stream = await new_stream(database, watcher)
    ws, first = await watching(server, watcher, stream)
    await send(ws, audio(first, 0, chunk))
    await say(ws, type="stop", capture_id=first)
    async with database.begin() as conn:
        await conn.execute(
            update(CaptureSession)
            .where(CaptureSession.id == first)
            .values(started_at=datetime.now(UTC) - timedelta(seconds=60))
        )

    reply = await say(ws, type="start", stream_id=stream.stream_id)
    await send(ws, audio(reply["capture_id"], 0, chunk))

    earlier, later = await published(redis)
    assert earlier.stream_time == 0
    assert later.stream_time == pytest.approx(55, abs=3)
    await ws.close()


async def test_a_browser_session_ends_where_its_last_chunk_did(
    server: str, watcher: Watcher, database: AsyncEngine, redis: Redis, chunk: bytes
) -> None:
    stream = await new_stream(database, watcher)
    ws, first = await watching(server, watcher, stream)
    await send(ws, audio(first, 0, chunk))
    # the browser skipped 15 s, so the session published 2 chunks but reaches 25 s
    await time_passes(database, stream, 20)
    await send(ws, audio(first, 4, chunk))
    await say(ws, type="stop", capture_id=first)

    reply = await say(ws, type="start", stream_id=stream.stream_id)
    await ws.send(audio(reply["capture_id"], 0, chunk))
    assert reason(await receive(ws)) == "before_start"
    await time_passes(database, stream, 25)
    assert (await send(ws, audio(reply["capture_id"], 5, chunk)))["type"] == "ack"

    assert (await published(redis))[-1].stream_time >= 25
    await ws.close()
