import asyncio
import io
import json
import uuid
import wave
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pytest
import structlog
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import Audio, AudioEnergy, MediaSegment
from stakeout_perception.common import StreamNotRegisteredError
from stakeout_perception.energy import (
    GROUP,
    EnergyMeter,
    consume_energy,
)
from stakeout_shared.bus import CAPTURE_SEGMENT, PERCEPTION_ENERGY, publish
from stakeout_shared.db import AudioEnergy as EnergyRow
from stakeout_shared.db import CaptureSession, Stream
from stakeout_shared.redis import create_redis
from stakeout_shared.segments import MEDIA_SEGMENT, segment_message_id
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client, create_s3_client

pytestmark = pytest.mark.integration

STREAM_ID = "yt:abc123"
CAPTURE_ID = "cap-1"
RATE = 16_000


def wav(samples: np.ndarray) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((samples * 32767).astype("<i2").tobytes())
    return buffer.getvalue()


def steps(*levels: float) -> bytes:
    return wav(np.concatenate([np.full(RATE, level, dtype=np.float32) for level in levels]))


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
async def s3(settings: Settings, bucket: str) -> AsyncIterator[S3Client]:
    async with create_s3_client(settings.storage) as client:
        yield client


@pytest.fixture
async def stream_pk(database: AsyncEngine) -> uuid.UUID:
    async with database.begin() as conn:
        pk = await conn.scalar(
            insert(Stream)
            .values(stream_id=STREAM_ID, platform="youtube", url="https://x", status="live")
            .returning(Stream.id)
        )
        assert isinstance(pk, uuid.UUID)
        await conn.execute(
            insert(CaptureSession).values(
                id=CAPTURE_ID, stream_id=pk, source="server", stream_time_offset=100.0
            )
        )
    return pk


@pytest.fixture
def meter(
    settings: Settings, database: AsyncEngine, redis: Any, s3: S3Client, stream_pk: uuid.UUID
) -> EnergyMeter:
    return EnergyMeter(settings, database, redis, s3)


async def segment(
    s3: S3Client,
    bucket: str,
    seq: int,
    audio: bytes,
    *,
    codec: str = "pcm_s16le",
    stream_id: str = STREAM_ID,
    duration: float = 5.0,
) -> MediaSegment:
    key = f"live/{stream_id}/{CAPTURE_ID}/audio/{seq}.wav"
    await s3.put_object(Bucket=bucket, Key=key, Body=audio)
    return MediaSegment(
        stream_id=stream_id,
        source="server",
        capture_id=CAPTURE_ID,
        seq=seq,
        stream_time=100.0 + seq * 5.0,
        wall_time=datetime.now(UTC),
        audio=Audio(uri=f"s3://{bucket}/{key}", codec=codec, sample_rate=RATE, duration=duration),
    )


async def published(redis: Any) -> list[tuple[str, AudioEnergy]]:
    return [
        (fields[b"id"].decode(), AudioEnergy.model_validate(json.loads(fields[b"data"])))
        for _, fields in await redis.xrange(PERCEPTION_ENERGY)
    ]


async def rows(database: AsyncEngine) -> list[Any]:
    async with database.connect() as conn:
        return list((await conn.execute(select(EnergyRow).order_by(EnergyRow.seq))).all())


async def test_a_segment_becomes_a_stored_and_published_energy_curve(
    meter: EnergyMeter,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
) -> None:
    await meter.handle(await segment(s3, bucket, 0, steps(0.1, 0.1, 0.5, 0.01, 0.0)))

    (row,) = await rows(database)
    assert (row.stream_id, row.capture_id, row.seq) == (stream_pk, CAPTURE_ID, 0)
    assert row.stream_time_start == 100.0
    assert row.rms_db == pytest.approx([-20.0, -20.0, -6.02, -40.0, -90.0], abs=0.05)
    assert row.peak_db == pytest.approx(-6.02, abs=0.05)

    ((msg_id, energy),) = await published(redis)
    assert msg_id == f"{STREAM_ID}:{CAPTURE_ID}:0:energy"
    assert energy.model_dump() == {
        "stream_id": STREAM_ID,
        "capture_id": CAPTURE_ID,
        "seq": 0,
        "stream_time_start": 100.0,
        "rms_db": row.rms_db,
        "peak_db": row.peak_db,
        "created_at": row.created_at,
    }


async def test_a_short_last_chunk_stores_fewer_values(
    meter: EnergyMeter, database: AsyncEngine, s3: S3Client, bucket: str
) -> None:
    await meter.handle(await segment(s3, bucket, 3, steps(0.1, 0.1), duration=2.0))
    (row,) = await rows(database)
    assert len(row.rms_db) == 2


async def test_a_redelivery_republishes_the_stored_row_without_a_second_one(
    meter: EnergyMeter, database: AsyncEngine, redis: Any, s3: S3Client, bucket: str
) -> None:
    message = await segment(s3, bucket, 0, steps(0.1, 0.1, 0.1, 0.1, 0.1))
    await meter.handle(message)
    await meter.handle(message)

    assert len(await rows(database)) == 1
    (first_id, first), (second_id, second) = await published(redis)
    assert first_id == second_id
    assert first == second


async def test_a_replay_segment_is_measured_like_a_live_one(
    meter: EnergyMeter,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
) -> None:
    message = await segment(s3, bucket, 0, steps(0.1, 0.1, 0.1, 0.1, 0.1))
    replay = message.model_copy(update={"source": "file"})
    await meter.handle(replay)
    assert len(await rows(database)) == 1
    assert len(await published(redis)) == 1


async def test_an_unknown_codec_is_logged_and_acked(
    meter: EnergyMeter,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
) -> None:
    with structlog.testing.capture_logs() as logs:
        await meter.handle(await segment(s3, bucket, 0, steps(0.1), codec="opus"))
    assert [e for e in logs if e["event"] == "bus.unknown_value"] == [
        {"event": "bus.unknown_value", "field": "audio", "value": "opus@16000", "log_level": "info"}
    ]
    assert await rows(database) == []
    assert await published(redis) == []


async def test_a_segment_of_an_unregistered_stream_is_retried(
    meter: EnergyMeter, s3: S3Client, bucket: str
) -> None:
    message = await segment(s3, bucket, 0, steps(0.1), stream_id="yt:nobody")
    with pytest.raises(StreamNotRegisteredError):
        await meter.handle(message)


async def test_energy_consumes_on_its_own_group_without_waiting_for_the_transcriber(
    settings: Settings,
    meter: EnergyMeter,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
) -> None:
    assert GROUP == "perception-energy"
    for seq in (2, 0, 1):
        message = await segment(s3, bucket, seq, steps(0.1, 0.1, 0.1, 0.1, 0.1))
        await publish(
            redis,
            CAPTURE_SEGMENT,
            MEDIA_SEGMENT,
            segment_message_id(STREAM_ID, CAPTURE_ID, seq),
            message,
            settings.bus,
        )
    stop = asyncio.Event()
    loop = asyncio.create_task(consume_energy(redis, meter, settings, stop, "test"))
    for _ in range(200):
        if len(await published(redis)) >= 3:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await loop

    assert sorted(row.seq for row in await rows(database)) == [0, 1, 2]
    assert (await redis.xpending(CAPTURE_SEGMENT, GROUP))["pending"] == 0
    assert "perception" not in {
        g["name"].decode() for g in await redis.xinfo_groups(CAPTURE_SEGMENT)
    }
