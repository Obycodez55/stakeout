import io
import json
import wave
from collections.abc import AsyncIterator
from typing import Any

import pytest

from stakeout_contracts import MediaSegment
from stakeout_shared.bus import CAPTURE_SEGMENT
from stakeout_shared.redis import create_redis
from stakeout_shared.segments import SegmentFrame, publish_segment
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client

pytestmark = pytest.mark.integration

STREAM_ID = "replay:set:run1"


def wav_bytes(samples: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * samples)
    return buf.getvalue()


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


async def publish_once(redis: Any, s3: Any, settings: Settings, bucket: str) -> MediaSegment:
    return await publish_segment(
        redis,
        s3,
        bucket=bucket,
        bus=settings.bus,
        stream_id=STREAM_ID,
        source="file",
        capture_id="run1",
        seq=2,
        stream_time=10.0,
        audio=wav_bytes(80_000),
        frames=[SegmentFrame(12.5, "scene_change", b"jpeg")],
    )


async def test_publishing_twice_writes_the_same_keys_and_message_id(
    settings: Settings, bucket: str, redis: Any
) -> None:
    async with create_s3_client(settings.storage) as s3:
        first = await publish_once(redis, s3, settings, bucket)
        second = await publish_once(redis, s3, settings, bucket)
        listed = await s3.list_objects_v2(Bucket=bucket)
        frame = await s3.get_object(Bucket=bucket, Key="replay/set/run1/frames/12500.jpg")
        assert await frame["Body"].read() == b"jpeg"

    keys = sorted(obj["Key"] for obj in listed["Contents"])
    assert keys == ["replay/set/run1/audio/2.wav", "replay/set/run1/frames/12500.jpg"]
    assert first.audio == second.audio
    assert first.frames == second.frames
    assert first.audio.uri == f"s3://{bucket}/replay/set/run1/audio/2.wav"
    assert first.audio.duration == 5.0

    entries = await redis.xrange(CAPTURE_SEGMENT)
    assert [fields[b"id"] for _, fields in entries] == [b"replay:set:run1:run1:2"] * 2
    assert {fields[b"type"] for _, fields in entries} == {b"MediaSegment"}
    payload = MediaSegment.model_validate(json.loads(entries[0][1][b"data"]))
    assert (payload.stream_id, payload.source, payload.seq) == (STREAM_ID, "file", 2)
