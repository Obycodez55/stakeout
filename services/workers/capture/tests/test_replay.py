import json
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_capture.build import build_replay_set
from stakeout_capture.replay import ReplayMediaError, ReplayRunIdTakenError, play_replay
from stakeout_capture.synth import generate_source
from stakeout_contracts import CaptureEnded, MediaSegment
from stakeout_shared.bus import CAPTURE_ENDED, CAPTURE_SEGMENT
from stakeout_shared.db import CaptureSession, Stream
from stakeout_shared.redis import create_redis
from stakeout_shared.replays import audio_file, read_manifest
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

PATTERNS = (("smptebars", 6), ("testsrc", 6))


@pytest.fixture(scope="module")
def replay_set(ffmpeg: None, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("replay")
    src = root / "src.mp4"
    generate_source(src, PATTERNS, size="320x180")
    return build_replay_set(src, "tiny", root / "replays", origin="synthetic:test")


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


async def segments(redis: Any) -> list[tuple[str, MediaSegment]]:
    return [
        (fields[b"id"].decode(), MediaSegment.model_validate(json.loads(fields[b"data"])))
        for _, fields in await redis.xrange(CAPTURE_SEGMENT)
    ]


async def object_keys(settings: Settings, bucket: str) -> list[str]:
    async with create_s3_client(settings.storage) as s3:
        listed = await s3.list_objects_v2(Bucket=bucket)
    return sorted(obj["Key"] for obj in listed.get("Contents", []))


async def test_replay_publishes_ordered_segments_with_media_in_storage(
    replay_set: Path, settings: Settings, bucket: str, redis: Any
) -> None:
    manifest = read_manifest(replay_set)
    stream_id = await play_replay(replay_set, settings, run_id="r1", pace="fast")

    assert stream_id == "replay:tiny:r1"
    published = await segments(redis)
    count = manifest.audio.chunk_count
    assert [seg.seq for _, seg in published] == list(range(count))
    assert [msg_id for msg_id, _ in published] == [f"{stream_id}:r1:{n}" for n in range(count)]
    assert [seg.stream_time for _, seg in published] == [n * 5.0 for n in range(count)]
    assert {(seg.stream_id, seg.source, seg.capture_id) for _, seg in published} == {
        (stream_id, "file", "r1")
    }
    published_frames = [f for _, seg in published for f in seg.frames or []]
    assert [f.stream_time for f in published_frames] == [f.stream_time for f in manifest.frames]
    for _, seg in published:
        for f in seg.frames or []:
            assert seg.stream_time <= f.stream_time < seg.stream_time + seg.audio.duration

    keys = await object_keys(settings, bucket)
    assert len(keys) == count + len(manifest.frames)
    async with create_s3_client(settings.storage) as s3:
        obj = await s3.get_object(Bucket=bucket, Key="replay/tiny/r1/audio/0.wav")
        assert await obj["Body"].read() == (replay_set / audio_file(0)).read_bytes()


async def test_rerunning_a_run_id_overwrites_objects_and_republishes_the_same_ids(
    replay_set: Path, settings: Settings, bucket: str, redis: Any
) -> None:
    await play_replay(replay_set, settings, run_id="again", pace="fast")
    first_keys = await object_keys(settings, bucket)
    first_ids = [msg_id for msg_id, _ in await segments(redis)]

    await play_replay(replay_set, settings, run_id="again", pace="fast")

    assert await object_keys(settings, bucket) == first_keys
    assert [msg_id for msg_id, _ in await segments(redis)] == first_ids * 2


async def test_each_run_without_an_id_gets_its_own_stream(
    replay_set: Path, settings: Settings, bucket: str
) -> None:
    a = await play_replay(replay_set, settings, pace="fast")
    b = await play_replay(replay_set, settings, pace="fast")
    assert a != b
    assert a.startswith("replay:tiny:")


async def test_missing_media_fails_before_publishing(
    replay_set: Path, settings: Settings, bucket: str, redis: Any, tmp_path: Path
) -> None:
    broken = tmp_path / "tiny"
    broken.mkdir()
    (broken / "manifest.json").write_bytes((replay_set / "manifest.json").read_bytes())
    with pytest.raises(ReplayMediaError, match="replay-build"):
        await play_replay(broken, settings, run_id="x", pace="fast")
    assert await segments(redis) == []


async def test_changed_media_warns_and_still_publishes(
    replay_set: Path, settings: Settings, bucket: str, redis: Any, tmp_path: Path
) -> None:
    changed = tmp_path / "tiny"
    shutil.copytree(replay_set, changed)
    manifest = read_manifest(changed)
    sha = dict(manifest.sha256)
    sha[audio_file(0)] = "0" * 64
    (changed / "manifest.json").write_text(
        json.dumps({**json.loads((changed / "manifest.json").read_text()), "sha256": sha})
    )
    with structlog.testing.capture_logs() as logs:
        await play_replay(changed, settings, run_id="changed", pace="fast")
    assert any(e["event"] == "replay.media_changed" and e["files"] == 1 for e in logs)
    assert len(await segments(redis)) == manifest.audio.chunk_count


async def registered(database: AsyncEngine) -> tuple[list[Stream], list[CaptureSession]]:
    async with AsyncSession(database) as db:
        streams = list(await db.scalars(select(Stream)))
        sessions = list(await db.scalars(select(CaptureSession)))
    return streams, sessions


async def test_a_replay_run_registers_its_stream_and_capture_session(
    replay_set: Path, settings: Settings, bucket: str, database: AsyncEngine
) -> None:
    manifest = read_manifest(replay_set)
    await play_replay(replay_set, settings, run_id="reg", pace="fast")

    streams, sessions = await registered(database)
    assert len(streams) == len(sessions) == 1
    stream, session = streams[0], sessions[0]
    assert stream.stream_id == "replay:tiny:reg"
    assert stream.platform == "replay"
    assert stream.url == "synthetic:test"
    assert stream.title == "tiny"
    assert stream.status == "ended"
    assert stream.start_offset == 0.0
    assert stream.origin_stream_id is None
    assert session.id == "reg"
    assert session.stream_id == stream.id
    assert session.source == "file"
    assert session.ended_reason == "replay_done"
    assert session.ended_at is not None
    assert session.last_seq == manifest.audio.chunk_count - 1
    assert session.last_heartbeat_at is not None
    assert session.stream_time_offset == 0.0


async def test_rerunning_a_run_id_reuses_its_rows(
    replay_set: Path, settings: Settings, bucket: str, database: AsyncEngine
) -> None:
    await play_replay(replay_set, settings, run_id="twice", pace="fast")
    (first_stream,), (first_session,) = await registered(database)

    await play_replay(replay_set, settings, run_id="twice", pace="fast")

    (stream,), (session,) = await registered(database)
    assert stream.id == first_stream.id
    assert session.id == first_session.id == "twice"
    assert session.ended_reason == "replay_done"
    assert session.ended_at is not None
    assert first_session.ended_at is not None
    assert session.ended_at >= first_session.ended_at


async def test_a_run_id_used_by_another_replay_set_is_refused(
    replay_set: Path,
    settings: Settings,
    bucket: str,
    database: AsyncEngine,
    redis: Any,
    tmp_path: Path,
) -> None:
    await play_replay(replay_set, settings, run_id="shared", pace="fast")
    other = tmp_path / "other"
    shutil.copytree(replay_set, other)
    raw = json.loads((other / "manifest.json").read_text())
    (other / "manifest.json").write_text(json.dumps({**raw, "name": "other"}))
    published = len(await segments(redis))

    with pytest.raises(ReplayRunIdTakenError, match="shared"):
        await play_replay(other, settings, run_id="shared", pace="fast")

    streams, sessions = await registered(database)
    assert [s.stream_id for s in streams] == ["replay:tiny:shared"]
    assert len(sessions) == 1
    assert len(await segments(redis)) == published


async def test_a_finished_replay_publishes_capture_ended(
    replay_set: Path, settings: Settings, bucket: str, redis: Any
) -> None:
    manifest = read_manifest(replay_set)
    await play_replay(replay_set, settings, run_id="done", pace="fast")

    [(_, fields)] = await redis.xrange(CAPTURE_ENDED)
    assert fields[b"type"] == b"CaptureEnded"
    assert fields[b"id"] == b"replay:tiny:done:done:ended"
    assert CaptureEnded.model_validate_json(fields[b"data"]) == CaptureEnded(
        stream_id="replay:tiny:done",
        capture_id="done",
        last_seq=manifest.audio.chunk_count - 1,
        reason="replay_done",
    )
