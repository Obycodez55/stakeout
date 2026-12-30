import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs
from triggers_support import (
    CAPTURE_ID,
    FakeVerifier,
    Seeded,
    alert_rows,
    hand_out,
    published,
    queue,
    said,
)

from stakeout_shared.bus import PERCEPTION_TRANSCRIPT
from stakeout_shared.db import CaptureSession, Stream, TranscriptChunk, Trigger, TriggerEvaluation
from stakeout_shared.settings import Settings, TriggersSettings
from stakeout_triggers.alerts import expire_ended
from stakeout_triggers.cascade import GROUP, Cascade
from stakeout_triggers.worker import expire, expire_loop

pytestmark = pytest.mark.integration


async def trigger_statuses(engine: AsyncEngine) -> dict[uuid.UUID, str]:
    async with engine.connect() as conn:
        rows = await conn.execute(select(Trigger.id, Trigger.status))
        return {pk: status for pk, status in rows}


async def end_stream(engine: AsyncEngine, seconds_ago: float) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(Stream).values(
                status="ended", updated_at=datetime.now(UTC) - timedelta(seconds=seconds_ago)
            )
        )


async def test_an_ended_streams_triggers_expire_and_its_drafts_are_removed(
    seeded: Seeded, database: AsyncEngine
) -> None:
    active = await seeded.trigger("price")
    paused = await seeded.trigger("price", status="paused")
    fired = await seeded.trigger("price", status="fired")
    draft = await seeded.trigger("price", status="draft")
    deleted = await seeded.trigger("price", status="deleted")

    await expire_ended(database, grace_s=60, max_s=1800, unchecked={})
    assert (await trigger_statuses(database))[active] == "active"

    await end_stream(database, seconds_ago=61)
    await expire_ended(database, grace_s=60, max_s=1800, unchecked={})
    await expire_ended(database, grace_s=60, max_s=1800, unchecked={})

    assert await trigger_statuses(database) == {
        active: "expired",
        paused: "expired",
        fired: "expired",
        draft: "deleted",
        deleted: "deleted",
    }


async def test_triggers_outlive_the_end_while_the_transcript_is_still_arriving(
    seeded: Seeded, cascade: Cascade, database: AsyncEngine
) -> None:
    trigger = await seeded.trigger("price")
    await end_stream(database, seconds_ago=1700)
    chunk = await seeded.chunk(0, "the price is out")

    await expire_ended(database, grace_s=60, max_s=1800, unchecked={})
    await cascade.on_chunk(chunk)

    assert len(await alert_rows(database)) == 1
    assert (await trigger_statuses(database))[trigger] == "fired"


NO_SWEEP = TriggersSettings(sweep_s=0)


async def end_capture(
    engine: AsyncEngine, seconds_ago: float = 0, last_seq: int | None = None
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(CaptureSession).values(
                ended_at=datetime.now(UTC) - timedelta(seconds=seconds_ago), last_seq=last_seq
            )
        )


async def store_all(engine: AsyncEngine, seconds_ago: float) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(TranscriptChunk).values(
                created_at=datetime.now(UTC) - timedelta(seconds=seconds_ago)
            )
        )


@pytest.mark.parametrize("handed_out", [False, True])
async def test_queued_speech_keeps_triggers_alive_until_it_is_checked(
    seeded: Seeded,
    cascade: Cascade,
    database: AsyncEngine,
    redis: Redis,
    settings: Settings,
    handed_out: bool,
) -> None:
    trigger = await seeded.trigger("price")
    other = await seeded.trigger("goal")
    chunk = await seeded.chunk(0, "the price is out")
    await queue(redis, settings, chunk)
    if handed_out:
        await hand_out(redis)
    await store_all(database, seconds_ago=600)
    await end_capture(database, seconds_ago=600, last_seq=0)
    await end_stream(database, seconds_ago=600)

    await expire(cascade, NO_SWEEP)
    assert set((await trigger_statuses(database)).values()) == {"active"}

    await cascade.on_chunk(chunk)
    if not handed_out:
        await hand_out(redis)
    [item] = await redis.xpending_range(PERCEPTION_TRANSCRIPT, GROUP, "-", "+", 10)
    await redis.xack(PERCEPTION_TRANSCRIPT, GROUP, item["message_id"])
    await expire(cascade, NO_SWEEP)

    assert len(await alert_rows(database)) == 1
    assert await trigger_statuses(database) == {trigger: "expired", other: "expired"}


async def test_speech_stuck_in_the_queue_keeps_triggers_for_30_minutes_and_is_logged(
    seeded: Seeded, cascade: Cascade, database: AsyncEngine, redis: Redis, settings: Settings
) -> None:
    trigger = await seeded.trigger("price")
    await queue(redis, settings, await seeded.chunk(0, "the price is out"))
    await end_stream(database, seconds_ago=1790)
    await store_all(database, seconds_ago=1790)
    await expire(cascade, NO_SWEEP)
    assert (await trigger_statuses(database))[trigger] == "active"

    await end_stream(database, seconds_ago=1801)
    with capture_logs() as logs:
        await expire(cascade, NO_SWEEP)
        await expire(cascade, NO_SWEEP)

    assert (await trigger_statuses(database))[trigger] == "expired"
    dropped = [entry for entry in logs if entry["event"] == "triggers.expired_unchecked"]
    assert [(entry["stream_id"], entry["unchecked"]) for entry in dropped] == [("yt:abc123", 1)]


async def test_one_streams_queue_does_not_keep_anothers_triggers(
    seeded: Seeded, cascade: Cascade, database: AsyncEngine, redis: Redis, settings: Settings
) -> None:
    trigger = await seeded.trigger("price")
    chunk = await seeded.chunk(0, "the price is out")
    await queue(redis, settings, chunk.model_copy(update={"stream_id": "yt:other"}))
    await store_all(database, seconds_ago=600)
    await end_stream(database, seconds_ago=600)

    await expire(cascade, NO_SWEEP)

    assert (await trigger_statuses(database))[trigger] == "expired"


@pytest.fixture
async def waiting(seeded: Seeded, cascade: Cascade, fake: FakeVerifier) -> uuid.UUID:
    """A trigger that alerted at 0 s, with a match at 5 s still waiting for its check."""
    cascade.settings = NO_SWEEP
    trigger = await seeded.trigger("price", kind="repeating")
    for seq in (0, 1):
        await cascade.on_chunk(await seeded.chunk(seq, "the price"))
    assert len(fake.calls) == 1
    return trigger


@pytest.mark.usefixtures("waiting")
async def test_a_match_waiting_when_a_capture_ends_is_judged_once(
    cascade: Cascade, fake: FakeVerifier, strong: FakeVerifier, database: AsyncEngine
) -> None:
    fake.answers = [said("yes", 0.95, new=True)]
    strong.answers = [said("yes", 0.95, new=True)]
    cascade.settings = TriggersSettings(sweep_s=0, trigger_gap_s=0)

    await expire(cascade, NO_SWEEP)
    assert len(fake.calls) == 1

    await end_capture(database, last_seq=1)
    await expire(cascade, NO_SWEEP)
    await expire(cascade, NO_SWEEP)

    assert [row.stream_time for row in await alert_rows(database)] == [0.0, 5.0]
    assert (len(fake.calls), len(strong.calls)) == (2, 1)


@pytest.mark.usefixtures("waiting")
async def test_a_waiting_match_is_judged_when_capture_restarts_under_a_live_stream(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, database: AsyncEngine
) -> None:
    await end_capture(database, last_seq=1)
    async with database.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(id="cap-2", stream_id=seeded.stream, source="file")
        )

    await expire(cascade, NO_SWEEP)

    rows = {row.seq: row for row in await seeded.evaluations()}
    assert rows[1].capture_id == CAPTURE_ID
    assert "verifier" in [d["stage"] for d in rows[1].decisions]
    assert len(fake.calls) == 2


async def test_a_waiting_match_waits_for_the_captures_last_chunk_or_a_quiet_minute(
    waiting: uuid.UUID, cascade: Cascade, fake: FakeVerifier, database: AsyncEngine
) -> None:
    await end_capture(database, seconds_ago=61, last_seq=9)
    await expire(cascade, NO_SWEEP)
    assert len(fake.calls) == 1

    await store_all(database, seconds_ago=61)
    await end_stream(database, seconds_ago=61)
    await expire(cascade, NO_SWEEP)

    assert len(fake.calls) == 2
    assert (await trigger_statuses(database))[waiting] == "expired"


async def test_a_failing_model_keeps_the_trigger_for_the_next_try(
    waiting: uuid.UUID, cascade: Cascade, fake: FakeVerifier, database: AsyncEngine
) -> None:
    await end_capture(database, seconds_ago=61, last_seq=1)
    await end_stream(database, seconds_ago=61)
    await store_all(database, seconds_ago=61)
    fake.answers = [RuntimeError("down")] * 5

    await expire(cascade, NO_SWEEP)
    assert (await trigger_statuses(database))[waiting] == "active"

    fake.answers = []
    await expire(cascade, NO_SWEEP)
    assert (await trigger_statuses(database))[waiting] == "expired"
    assert "verifier" in [d["stage"] for d in (await _last(database)).decisions]


async def _last(engine: AsyncEngine) -> Any:
    async with engine.connect() as conn:
        rows = await conn.execute(select(TriggerEvaluation).order_by(TriggerEvaluation.seq.desc()))
        return rows.first()


@pytest.mark.usefixtures("waiting")
async def test_a_waiting_match_judged_before_a_crash_still_alerts_without_asking_again(
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    redis: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.answers = [said("yes", 0.95, new=True)]
    strong.answers = [said("yes", 0.95, new=True)]
    cascade.settings = TriggersSettings(sweep_s=0, trigger_gap_s=0)
    await end_capture(database, last_seq=1)

    async def crash(*_: object) -> None:
        raise RuntimeError

    with monkeypatch.context() as patched:
        patched.setattr(cascade, "_act", crash)
        await expire(cascade, NO_SWEEP)
    assert len(await alert_rows(database)) == 1

    await expire(cascade, NO_SWEEP)

    assert len(await alert_rows(database)) == 2
    assert (len(fake.calls), len(strong.calls)) == (2, 1)
    assert len(await published(redis)) == 2


@pytest.mark.usefixtures("waiting")
async def test_a_slow_model_does_not_hold_up_shutdown(
    cascade: Cascade, fake: FakeVerifier, database: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked, stop = asyncio.Event(), asyncio.Event()

    async def slow(*_: object) -> None:
        asked.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(fake, "complete", slow)
    await end_capture(database, last_seq=1)
    loop = asyncio.create_task(expire_loop(cascade, NO_SWEEP, stop))
    async with asyncio.timeout(10):
        await asked.wait()
        stop.set()
        await loop
