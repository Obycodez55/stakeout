import hashlib
import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_capture.pipeline import wav_bytes
from stakeout_capture.record import RecordError, record_replay_set
from stakeout_capture.replay import play_replay
from stakeout_contracts import MediaSegment
from stakeout_shared.bus import CAPTURE_SEGMENT
from stakeout_shared.db import CaptureSession, Stream, uuid7
from stakeout_shared.redis import create_redis
from stakeout_shared.replays import read_manifest, verify_media
from stakeout_shared.segments import SegmentFrame, publish_segment
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

STREAM_ID = "yt:4t4AQ15yj1M"
URL = "https://www.youtube.com/watch?v=4t4AQ15yj1M"
OFFSET = 3_021_626.9
VERSIONS = {"yt-dlp": "2026.12.6", "streamlink": "8.6.3", "ffmpeg": "7.1"}


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


async def add_stream(engine: AsyncEngine) -> uuid.UUID:
    pk = uuid7()
    async with engine.begin() as conn:
        await conn.execute(
            insert(Stream).values(
                id=pk,
                stream_id=STREAM_ID,
                platform="youtube",
                url=URL,
                status="live",
                broadcast_started_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
    return pk


async def capture(
    engine: AsyncEngine,
    settings: Settings,
    redis: Any,
    stream_pk: uuid.UUID,
    chunks: int,
    *,
    last_samples: int = 80_000,
) -> str:
    capture_id = str(uuid7())
    async with engine.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id=capture_id,
                stream_id=stream_pk,
                source="server",
                stream_time_offset=OFFSET,
                last_seq=chunks - 1,
                tool_versions=VERSIONS,
                ended_at=func.now(),
                ended_reason="stream_ended",
            )
        )
    async with create_s3_client(settings.storage) as s3:
        for seq in range(chunks):
            samples = last_samples if seq == chunks - 1 else 80_000
            pcm = bytes([seq % 251, seq % 7]) * samples
            frames = []
            if seq % 4 == 0:
                t_ms = seq * 5000 + 37
                frames.append(
                    SegmentFrame(OFFSET + t_ms / 1000, "scheduled", f"jpeg-{t_ms}".encode())
                )
            await publish_segment(
                redis,
                s3,
                bucket=settings.storage.bucket,
                bus=settings.bus,
                stream_id=STREAM_ID,
                source="server",
                capture_id=capture_id,
                seq=seq,
                stream_time=OFFSET + seq * 5.0,
                audio=wav_bytes(pcm),
                frames=frames,
                stream_pk=stream_pk,
            )
    return capture_id


async def published(redis: Any, stream_id: str, capture_id: str) -> list[MediaSegment]:
    segments = [
        MediaSegment.model_validate(json.loads(fields[b"data"]))
        for _, fields in await redis.xrange(CAPTURE_SEGMENT)
    ]
    return [s for s in segments if s.stream_id == stream_id and s.capture_id == capture_id]


async def fingerprint(
    settings: Settings, segments: list[MediaSegment]
) -> list[tuple[int, str, list[int]]]:
    start = segments[0].stream_time
    result = []
    async with create_s3_client(settings.storage) as s3:
        for seg in segments:
            bucket, _, key = seg.audio.uri.removeprefix("s3://").partition("/")
            obj = await s3.get_object(Bucket=bucket, Key=key)
            async with obj["Body"] as body:
                digest = hashlib.sha256(await body.read()).hexdigest()
            frames = [round((f.stream_time - start) * 1000) for f in seg.frames or []]
            result.append((seg.seq, digest, frames))
    return result


async def test_a_recorded_session_replays_identically(
    database: AsyncEngine, settings: Settings, bucket: str, redis: Any, tmp_path: Path
) -> None:
    pk = await add_stream(database)
    capture_id = await capture(database, settings, redis, pk, 9, last_samples=12_345)

    set_dir = await record_replay_set(settings, pk, "rec", tmp_path)

    manifest = read_manifest(set_dir)
    assert verify_media(set_dir, manifest).missing == []
    assert manifest.audio.chunk_count == 9
    assert manifest.audio.total_samples == 8 * 80_000 + 12_345
    assert [f.stream_time for f in manifest.frames] == [0.037, 20.037, 40.037]
    p = manifest.provenance
    assert (p.origin, p.origin_stream_id, p.start_offset) == (URL, STREAM_ID, OFFSET)
    assert p.end_offset == pytest.approx(OFFSET + manifest.duration)
    versions = (p.ffmpeg_version, p.yt_dlp_version, p.streamlink_version)
    assert versions == ("7.1", "2026.12.6", "8.6.3")
    assert manifest.build.scene_threshold is None

    replay_stream = await play_replay(set_dir, settings, run_id="r1", pace="fast")
    live = await published(redis, STREAM_ID, capture_id)
    replayed = await published(redis, replay_stream, "r1")
    assert [s.stream_time for s in replayed] == [n * 5.0 for n in range(9)]
    assert await fingerprint(settings, replayed) == await fingerprint(settings, live)


async def test_the_longest_session_is_recorded_by_default(
    database: AsyncEngine, settings: Settings, bucket: str, redis: Any, tmp_path: Path
) -> None:
    pk = await add_stream(database)
    await capture(database, settings, redis, pk, 2)
    longest = await capture(database, settings, redis, pk, 4)
    short = await capture(database, settings, redis, pk, 3)

    default = await record_replay_set(settings, pk, "a", tmp_path)
    assert read_manifest(default).audio.chunk_count == 4
    chosen = await record_replay_set(settings, pk, "b", tmp_path, capture_id=short)
    assert read_manifest(chosen).audio.chunk_count == 3
    assert longest != short


async def test_expired_media_fails_and_leaves_no_set(
    database: AsyncEngine, settings: Settings, bucket: str, redis: Any, tmp_path: Path
) -> None:
    pk = await add_stream(database)
    capture_id = await capture(database, settings, redis, pk, 3)
    async with create_s3_client(settings.storage) as s3:
        await s3.delete_object(Bucket=bucket, Key=f"live/{pk}/{capture_id}/audio/1.wav")

    with pytest.raises(RecordError, match="no longer in storage"):
        await record_replay_set(settings, pk, "gone", tmp_path)
    assert os.listdir(tmp_path) == []


async def test_segments_trimmed_from_the_bus_fail(
    database: AsyncEngine, settings: Settings, bucket: str, redis: Any, tmp_path: Path
) -> None:
    pk = await add_stream(database)
    await capture(database, settings, redis, pk, 3)
    first_id = (await redis.xrange(CAPTURE_SEGMENT, count=1))[0][0]
    await redis.xdel(CAPTURE_SEGMENT, first_id)

    with pytest.raises(RecordError, match="trimmed by bus retention"):
        await record_replay_set(settings, pk, "trimmed", tmp_path)


async def test_an_existing_set_needs_force(
    database: AsyncEngine, settings: Settings, bucket: str, redis: Any, tmp_path: Path
) -> None:
    pk = await add_stream(database)
    await capture(database, settings, redis, pk, 2)
    await record_replay_set(settings, pk, "dup", tmp_path)

    with pytest.raises(RecordError, match="--force"):
        await record_replay_set(settings, pk, "dup", tmp_path)
    await record_replay_set(settings, pk, "dup", tmp_path, force=True)
    assert os.listdir(tmp_path) == ["dup"]


async def test_an_unknown_stream_fails(settings: Settings, tmp_path: Path) -> None:
    with pytest.raises(RecordError, match="no stream"):
        await record_replay_set(settings, uuid7(), "x", tmp_path)


async def put_raw_chat(
    settings: Settings, stream_pk: uuid.UUID, minute: int, times: list[float]
) -> None:
    body = "".join(
        json.dumps(
            {
                "id": f"m{t}",
                "stream_time": t,
                "sent_at": "2026-12-01T00:00:00+00:00",
                "author_hash": "a1",
                "text": f"hi {t}",
                "emotes": [],
            }
        )
        + "\n"
        for t in times
    )
    async with create_s3_client(settings.storage) as s3:
        await s3.put_object(
            Bucket=settings.storage.bucket,
            Key=f"live/{stream_pk}/chat/{minute}.jsonl",
            Body=body.encode(),
        )


async def test_recording_copies_the_chat_in_the_span_with_stream_time_from_zero(
    database: AsyncEngine, settings: Settings, bucket: str, redis: Any, tmp_path: Path
) -> None:
    pk = await add_stream(database)
    await capture(database, settings, redis, pk, 9, last_samples=12_345)
    first_minute = int(OFFSET // 60)
    await put_raw_chat(settings, pk, first_minute, [OFFSET - 5, OFFSET + 2, OFFSET + 10])
    await put_raw_chat(settings, pk, first_minute + 1, [OFFSET + 34.1, OFFSET + 60.0])
    await put_raw_chat(settings, pk, first_minute + 7, [OFFSET + 400])

    set_dir = await record_replay_set(settings, pk, "chatty", tmp_path)

    chat_file = set_dir / "media" / "chat.jsonl"
    lines = [json.loads(raw) for raw in chat_file.read_text().splitlines()]
    assert [m["stream_time"] for m in lines] == pytest.approx([2.0, 10.0, 34.1])
    assert {m["text"] for m in lines} == {f"hi {OFFSET + d}" for d in (2, 10, 34.1)}
    manifest = read_manifest(set_dir)
    assert manifest.chat is not None
    assert (manifest.chat.platform, manifest.chat.message_count) == ("youtube", 3)
    assert manifest.chat.sha256 == hashlib.sha256(chat_file.read_bytes()).hexdigest()
    assert verify_media(set_dir, manifest).missing == []


async def test_a_stream_without_raw_chat_records_a_set_without_chat(
    database: AsyncEngine, settings: Settings, bucket: str, redis: Any, tmp_path: Path
) -> None:
    pk = await add_stream(database)
    await capture(database, settings, redis, pk, 3)

    set_dir = await record_replay_set(settings, pk, "quiet", tmp_path)

    assert read_manifest(set_dir).chat is None
    assert not (set_dir / "media" / "chat.jsonl").exists()
