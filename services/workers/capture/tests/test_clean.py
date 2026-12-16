import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_capture.clean import delete_run, list_runs, run_clean
from stakeout_shared.db import (
    Alert,
    AlertDelivery,
    AudioEnergy,
    CaptureSession,
    ChatWindow,
    Feedback,
    FuserRun,
    HypePoint,
    ModelCall,
    Moment,
    Stream,
    Summary,
    TranscriptChunk,
    User,
)
from stakeout_shared.segments import key_prefix
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client, create_s3_client

pytestmark = pytest.mark.integration

OLD = datetime(2026, 1, 1, tzinfo=UTC)


async def seed_run(
    engine: AsyncEngine, stream_id: str, capture_id: str, platform: str, *, ended: bool = True
) -> uuid.UUID:
    async with engine.begin() as conn:
        pk = await conn.scalar(
            insert(Stream)
            .values(stream_id=stream_id, platform=platform, url="x", status="ended")
            .returning(Stream.id)
        )
        assert isinstance(pk, uuid.UUID)
        await conn.execute(
            insert(CaptureSession).values(
                id=capture_id,
                stream_id=pk,
                source="file",
                ended_at=datetime.now(UTC) if ended else None,
            )
        )
        call = await conn.scalar(
            insert(ModelCall)
            .values(
                stream_id=pk, role="fuser", provider="ollama", model="q", latency_ms=1, outcome="ok"
            )
            .returning(ModelCall.id)
        )
        await conn.execute(
            insert(TranscriptChunk).values(
                stream_id=pk,
                capture_id=capture_id,
                seq=0,
                stream_time_start=0,
                stream_time_end=5,
                text="x",
                has_speech=True,
                model_call_id=call,
            )
        )
        await conn.execute(
            insert(AudioEnergy).values(
                stream_id=pk,
                capture_id=capture_id,
                seq=0,
                stream_time_start=0,
                rms_db=[-30.0],
                peak_db=-20,
            )
        )
        await conn.execute(
            insert(Summary).values(
                stream_id=pk,
                capture_id=capture_id,
                level="minute",
                range_start=0,
                range_end=60,
                text="x",
                has_speech=True,
                model_call_id=call,
            )
        )
        await conn.execute(
            insert(ChatWindow).values(
                stream_id=pk,
                window_start=0,
                window_end=10,
                chat_available=True,
                message_count=1,
                unique_authors=1,
                emote_count=0,
                top_emotes=[],
                top_tokens=[],
                sample=[],
                source="replay",
            )
        )
        await conn.execute(
            insert(HypePoint).values(
                stream_id=pk, window_start=0, window_end=10, score=50, components={}
            )
        )
        run = await conn.scalar(
            insert(FuserRun)
            .values(stream_id=pk, capture_id=capture_id, window_last_seq=0, model_call_id=call)
            .returning(FuserRun.id)
        )
        moment = await conn.scalar(
            insert(Moment)
            .returning(Moment.id)
            .values(
                stream_id=pk,
                stream_time_start=0,
                stream_time_end=5,
                kind="scene",
                title="t",
                detail="d",
                evidence=[],
                confidence=0.5,
                fuser_run_id=run,
            )
        )
        user = await conn.scalar(insert(User).returning(User.id))
        alert = await conn.scalar(
            insert(Alert)
            .values(
                user_id=user,
                stream_id=pk,
                kind="automatic",
                moment_id=moment,
                stream_time=0,
                title="t",
                decision={},
                source_created_at=OLD,
            )
            .returning(Alert.id)
        )
        await conn.execute(
            insert(AlertDelivery).values(
                alert_id=alert, channel="telegram", target="1", status="sent"
            )
        )
        await conn.execute(
            insert(Feedback).values(user_id=user, alert_id=alert, rating=1, channel="telegram")
        )
        await conn.execute(
            insert(Feedback).values(user_id=user, moment_id=moment, rating=1, channel="web")
        )
        await conn.execute(update(Stream).where(Stream.id == pk).values(updated_at=OLD))
    return pk


async def put(s3: S3Client, bucket: str, key: str, size: int = 10) -> None:
    await s3.put_object(Bucket=bucket, Key=key, Body=b"x" * size)


async def keys(s3: S3Client, bucket: str) -> list[str]:
    listed = await s3.list_objects_v2(Bucket=bucket)
    return sorted(obj["Key"] for obj in listed.get("Contents", []))


async def count(engine: AsyncEngine, table: Any, pk: uuid.UUID) -> int:
    async with engine.connect() as conn:
        value = await conn.scalar(
            select(func.count()).select_from(table).where(table.stream_id == pk)
        )
    return int(value or 0)


@pytest.fixture
async def s3(settings: Settings, bucket: str) -> S3Client:
    async with create_s3_client(settings.storage) as client:
        yield client


async def test_listing_shows_row_counts_and_bytes_for_replay_runs_only(
    database: AsyncEngine, s3: S3Client, bucket: str
) -> None:
    await seed_run(database, "replay:_synthetic:r1", "r1", "replay")
    await seed_run(database, "yt:live1", "live-cap", "youtube")
    await put(s3, bucket, "replay/_synthetic/r1/audio/0.wav", 100)
    await put(s3, bucket, "replay/_synthetic/r1/frames/1.jpg", 50)

    runs = await list_runs(database, s3, bucket)

    [run] = runs
    assert (run.set_name, run.run_id) == ("_synthetic", "r1")
    assert run.rows["moments"] == 1 and run.rows["transcript_chunks"] == 1
    assert run.rows["model_calls"] == 1
    assert (run.rows["alert_deliveries"], run.rows["feedback"]) == (1, 2)
    assert (run.objects, run.bytes) == (2, 150)
    assert not run.running


async def test_filters_pick_runs_by_set_run_id_and_age(
    database: AsyncEngine, s3: S3Client, bucket: str
) -> None:
    await seed_run(database, "replay:a:r1", "r1", "replay")
    await seed_run(database, "replay:a:r2", "r2", "replay")
    await seed_run(database, "replay:b:r3", "r3", "replay")
    async with database.begin() as conn:
        await conn.execute(
            update(Stream)
            .where(Stream.stream_id == "replay:b:r3")
            .values(updated_at=datetime.now(UTC))
        )

    def ids(runs: list) -> list[str]:  # type: ignore[type-arg]
        return sorted(r.run_id for r in runs)

    assert ids(await list_runs(database, s3, bucket, set_name="a")) == ["r1", "r2"]
    assert ids(await list_runs(database, s3, bucket, run_id="r3")) == ["r3"]
    assert ids(await list_runs(database, s3, bucket, older_than=timedelta(days=7))) == ["r1", "r2"]
    assert ids(await list_runs(database, s3, bucket, set_name="a", run_id="r2")) == ["r2"]


async def test_deleting_a_run_removes_it_and_leaves_live_data_alone(
    database: AsyncEngine, s3: S3Client, bucket: str
) -> None:
    replay_pk = await seed_run(database, "replay:_synthetic:r1", "r1", "replay")
    other_pk = await seed_run(database, "replay:_synthetic:r2", "r2", "replay")
    live_pk = await seed_run(database, "yt:live1", "live-cap", "youtube")
    replay_prefix = key_prefix("replay:_synthetic:r1", "file", "r1")
    other_prefix = key_prefix("replay:_synthetic:r2", "file", "r2")
    live_prefix = key_prefix("yt:live1", "server", "live-cap", live_pk)
    for prefix in (replay_prefix, other_prefix, live_prefix):
        await put(s3, bucket, f"{prefix}/audio/0.wav")
    async with database.connect() as conn:
        replay_call = await conn.scalar(
            select(ModelCall.id).where(ModelCall.stream_id == replay_pk)
        )

    [run] = await list_runs(database, s3, bucket, run_id="r1")
    await delete_run(database, s3, bucket, run)

    for table in (
        HypePoint,
        ChatWindow,
        AudioEnergy,
        Moment,
        FuserRun,
        Summary,
        TranscriptChunk,
        CaptureSession,
        Alert,
    ):
        assert await count(database, table, replay_pk) == 0
        assert await count(database, table, other_pk) == 1
        assert await count(database, table, live_pk) == 1
    async with database.connect() as conn:
        assert await conn.scalar(select(func.count()).select_from(AlertDelivery)) == 2
        assert await conn.scalar(select(func.count()).select_from(Feedback)) == 4
        assert await conn.scalar(select(Stream.id).where(Stream.id == replay_pk)) is None
        assert await conn.scalar(select(Stream.id).where(Stream.id == live_pk)) == live_pk
        kept = await conn.scalar(select(ModelCall.stream_id).where(ModelCall.id == replay_call))
        assert kept is None
        assert await conn.scalar(select(func.count()).select_from(ModelCall)) == 3
        assert (
            await conn.scalar(
                select(func.count()).select_from(ModelCall).where(ModelCall.stream_id == live_pk)
            )
            == 1
        )
    assert await keys(s3, bucket) == [
        f"{live_prefix}/audio/0.wav",
        f"{other_prefix}/audio/0.wav",
    ]


async def test_a_run_still_capturing_is_listed_but_not_deleted(
    database: AsyncEngine, s3: S3Client, bucket: str
) -> None:
    pk = await seed_run(database, "replay:_synthetic:busy", "busy", "replay", ended=False)

    [run] = await list_runs(database, s3, bucket)
    assert run.running
    with pytest.raises(RuntimeError, match="still running"):
        await delete_run(database, s3, bucket, run)
    assert await count(database, Moment, pk) == 1


async def test_the_command_only_lists_without_yes_and_deletes_with_it(
    settings: Settings,
    database: AsyncEngine,
    s3: S3Client,
    bucket: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pk = await seed_run(database, "replay:_synthetic:r1", "r1", "replay")
    await put(s3, bucket, "replay/_synthetic/r1/audio/0.wav")

    await run_clean(settings, older_than=None, set_name=None, run_id=None, yes=False)
    out = capsys.readouterr().out
    assert "replay:_synthetic:r1" in out and "pass --yes" in out
    assert await count(database, Moment, pk) == 1
    assert len(await keys(s3, bucket)) == 1

    await run_clean(settings, older_than=None, set_name=None, run_id="r1", yes=True)
    assert await count(database, Moment, pk) == 0
    assert await keys(s3, bucket) == []
