import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs

from stakeout_contracts import AudioEnergy, CaptureEnded, ChatWindow, TranscriptChunk
from stakeout_contracts import HypePoint as HypePointMessage
from stakeout_shared.bus import (
    CAPTURE_ENDED,
    PERCEPTION_CHAT,
    PERCEPTION_ENERGY,
    PERCEPTION_TRANSCRIPT,
    UNDERSTANDING_HYPE,
    publish,
)
from stakeout_shared.db import AudioEnergy as EnergyRow
from stakeout_shared.db import (
    CaptureSession,
    FuserRun,
    HypePoint,
    Moment,
    Stream,
)
from stakeout_shared.db import ChatWindow as ChatRow
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_understanding.hype import HypeMeter, consume_hype

pytestmark = pytest.mark.integration

STREAM_ID = "yt:hype123"
CAPTURE_ID = "cap-hype"
SPIKE = 25


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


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
            insert(CaptureSession).values(id=CAPTURE_ID, stream_id=pk, source="server")
        )
    return pk


@pytest.fixture
def meter(database: AsyncEngine, settings: Settings, redis: Any) -> HypeMeter:
    return HypeMeter(database, settings.hype, redis, settings.bus)


def msgs(i: int) -> int:
    return SPIKE * 2 if i == SPIKE else 2 + i % 3


async def seed(
    database: AsyncEngine,
    pk: uuid.UUID,
    windows: range,
    *,
    chat: bool = True,
    energy: bool = True,
    speech: bool = True,
    moments: bool = True,
) -> None:
    async with database.begin() as conn:
        run = None
        if moments:
            run = await conn.scalar(
                insert(FuserRun)
                .values(stream_id=pk, capture_id=CAPTURE_ID, window_last_seq=10_000)
                .returning(FuserRun.id)
            )
        for i in windows:
            w = i * 10
            spike = i == SPIKE
            if chat:
                await conn.execute(
                    insert(ChatRow).values(
                        stream_id=pk,
                        window_start=w,
                        window_end=w + 10,
                        chat_available=True,
                        message_count=msgs(i),
                        unique_authors=msgs(i),
                        emote_count=0,
                        top_emotes=[],
                        top_tokens=[{"token": "lol", "count": 40 if spike else 1 + i % 2}],
                        sample=[],
                        source="youtube",
                    )
                )
            for half in range(2):
                seq = i * 2 + half
                if energy:
                    base = -20.0 if spike else -40.0 - i % 4
                    await conn.execute(
                        insert(EnergyRow).values(
                            stream_id=pk,
                            capture_id=CAPTURE_ID,
                            seq=seq,
                            stream_time_start=w + half * 5.0,
                            rms_db=[base] * 5,
                            peak_db=base + 6,
                        )
                    )
                if speech:
                    await conn.execute(
                        insert(TranscriptRow).values(
                            stream_id=pk,
                            capture_id=CAPTURE_ID,
                            seq=seq,
                            stream_time_start=w + half * 5.0,
                            stream_time_end=w + half * 5.0 + 5.0,
                            text=" ".join(["word"] * (30 if spike else 10 + i % 3)),
                            has_speech=True,
                        )
                    )
            if moments and run is not None and (spike or i % 2 == 0):
                for _ in range(3 if spike else 1):
                    await conn.execute(
                        insert(Moment).values(
                            stream_id=pk,
                            stream_time_start=w + 1.0,
                            stream_time_end=w + 6.0,
                            kind="statement",
                            title="m",
                            detail="",
                            evidence=[],
                            confidence=0.5,
                            fuser_run_id=run,
                        )
                    )


def chat_window(start: int) -> ChatWindow:
    return ChatWindow(
        stream_id=STREAM_ID,
        window_start=start,
        window_end=start + 10,
        chat_available=True,
        message_count=1,
        unique_authors=1,
        emote_count=0,
        top_emotes=[],
        top_tokens=[],
        sample=[],
        source="youtube",
    )


def energy_after(clock: float) -> AudioEnergy:
    return AudioEnergy(
        stream_id=STREAM_ID,
        capture_id=CAPTURE_ID,
        seq=int(clock // 5) - 1,
        stream_time_start=clock - 5,
        rms_db=[-40.0] * 5,
        peak_db=-30.0,
        created_at="2026-12-09T00:00:00Z",
    )


async def close_session(database: AsyncEngine, last_seq: int) -> None:
    async with database.begin() as conn:
        await conn.execute(
            update(CaptureSession)
            .where(CaptureSession.id == CAPTURE_ID)
            .values(ended_at=func.now(), last_seq=last_seq)
        )


def ended(last_seq: int | None) -> CaptureEnded:
    return CaptureEnded(
        stream_id=STREAM_ID, capture_id=CAPTURE_ID, last_seq=last_seq, reason="stream_ended"
    )


async def points(database: AsyncEngine) -> list[HypePoint]:
    async with database.connect() as conn:
        rows = await conn.execute(select(HypePoint).order_by(HypePoint.window_start))
        return [HypePoint(**dict(r._mapping)) for r in rows]


async def starts(database: AsyncEngine) -> list[int]:
    return [p.window_start for p in await points(database)]


async def test_no_point_before_eighteen_windows_then_the_first_three_minutes_backfill(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 18))

    await meter.on_energy(energy_after(209.0))
    assert await starts(database) == []

    await meter.on_energy(energy_after(210.0))
    assert await starts(database) == list(range(0, 180, 10))


async def test_a_point_lands_once_an_input_reaches_thirty_seconds_past_its_window(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 20))
    await meter.on_energy(energy_after(210.0))
    assert await starts(database) == list(range(0, 180, 10))

    await meter.on_energy(energy_after(229.0))
    assert max(await starts(database)) == 180
    await meter.on_energy(energy_after(230.0))
    assert max(await starts(database)) == 190
    point = (await points(database))[-1]
    assert point.window_end == 200
    assert 0 <= point.score <= 100
    assert set(point.components) >= {"chat_rate", "audio_energy"}


async def published(redis: Any) -> list[tuple[str, HypePointMessage]]:
    return [
        (fields[b"id"].decode(), HypePointMessage.model_validate_json(fields[b"data"]))
        for _, fields in await redis.xrange(UNDERSTANDING_HYPE)
    ]


async def test_each_stored_point_is_published_once(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter, redis: Any
) -> None:
    await seed(database, stream_pk, range(0, 20))
    await meter.on_energy(energy_after(230.0))
    await meter.on_energy(energy_after(230.0))

    sent = await published(redis)
    assert [m.window_start for _, m in sent] == await starts(database)
    last_id, last = sent[-1]
    stored = (await points(database))[-1]
    assert last_id == f"{STREAM_ID}:hype:190"
    assert (last.stream_id, last.window_end, last.score) == (STREAM_ID, 200, stored.score)
    assert last.created_at == stored.created_at


async def test_a_restarted_worker_republishes_the_last_three_minutes(
    database: AsyncEngine,
    stream_pk: uuid.UUID,
    meter: HypeMeter,
    redis: Any,
    settings: Settings,
) -> None:
    await seed(database, stream_pk, range(0, 30))
    await meter.on_energy(energy_after(330.0))
    await redis.delete(UNDERSTANDING_HYPE)

    restarted = HypeMeter(database, settings.hype, redis, settings.bus)
    await restarted.on_energy(energy_after(330.0))

    assert [m.window_start for _, m in await published(redis)] == list(range(110, 300, 10))


async def test_a_chat_spike_peaks_and_ordinary_windows_stay_low(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 40))
    await meter.on_chat(chat_window(360))

    by_start = {p.window_start: p for p in await points(database)}
    assert by_start[SPIKE * 10].score >= 90
    assert max(p.score for w, p in by_start.items() if w != SPIKE * 10) < 50
    spike = by_start[SPIKE * 10].components
    assert set(spike) == {
        "chat_rate",
        "chat_burst",
        "audio_energy",
        "moment_density",
        "speech_pace",
    }
    assert sum(c["weight"] for c in spike.values()) == pytest.approx(1.0)
    assert spike["chat_rate"]["raw"] == pytest.approx(SPIKE * 2 / 10)
    assert spike["audio_energy"]["raw"] == pytest.approx(-20.0)
    assert spike["speech_pace"]["raw"] == pytest.approx(6.0)
    assert spike["moment_density"]["raw"] == 3


async def test_a_redelivered_input_makes_no_second_point(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 22))
    msg = energy_after(250.0)

    await meter.on_energy(msg)
    first = await points(database)
    assert len(first) > 0
    await meter.on_energy(msg)
    await asyncio.gather(meter.on_energy(msg), meter.on_chat(chat_window(210)))

    again = await points(database)
    assert [(p.id, p.window_start, p.score) for p in again] == [
        (p.id, p.window_start, p.score) for p in first
    ]
    async with database.connect() as conn:
        total = await conn.scalar(select(func.count()).select_from(HypePoint))
        distinct = await conn.scalar(
            select(func.count(func.distinct(HypePoint.window_start))).select_from(HypePoint)
        )
    assert total == distinct


async def test_capture_ended_flushes_the_windows_still_waiting(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 24))
    await meter.on_energy(energy_after(250.0))
    assert max(await starts(database)) == 210

    await close_session(database, 47)
    await meter.on_capture_ended(ended(47))
    assert max(await starts(database)) == 230
    assert await starts(database) == list(range(0, 240, 10))

    await meter.on_capture_ended(ended(47))
    assert len(await points(database)) == 24


async def test_capture_ended_keeps_the_hold_while_another_session_is_open(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 24))
    await meter.on_energy(energy_after(250.0))
    assert max(await starts(database)) == 210

    await meter.on_capture_ended(ended(47))
    assert max(await starts(database)) == 210


async def test_capture_ended_waits_for_the_last_transcript_chunk(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 22), speech=False)
    await meter.on_capture_ended(ended(43))
    assert await starts(database) == []

    async with database.begin() as conn:
        await conn.execute(
            insert(TranscriptRow).values(
                stream_id=stream_pk,
                capture_id=CAPTURE_ID,
                seq=43,
                stream_time_start=215.0,
                stream_time_end=220.0,
                text="done",
                has_speech=True,
            )
        )
        await conn.execute(
            update(CaptureSession)
            .where(CaptureSession.id == CAPTURE_ID)
            .values(ended_at=func.now(), last_seq=43)
        )
    await meter.on_chunk(
        TranscriptChunk(
            stream_id=STREAM_ID,
            capture_id=CAPTURE_ID,
            seq=43,
            stream_time_start=215.0,
            stream_time_end=220.0,
            text="done",
            has_speech=True,
            created_at="2026-12-09T00:00:00Z",
        )
    )
    assert await starts(database) == list(range(0, 220, 10))


async def test_words_in_a_sliver_of_audio_at_the_end_make_no_point(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 24))
    async with database.begin() as conn:
        await conn.execute(
            insert(TranscriptRow).values(
                stream_id=stream_pk,
                capture_id=CAPTURE_ID,
                seq=10_001,
                stream_time_start=240.0,
                stream_time_end=240.02,
                text="thanks for watching everyone",
                has_speech=True,
            )
        )
    await close_session(database, 10_001)
    await meter.on_capture_ended(ended(10_001))
    assert max(await starts(database)) == 230


async def test_missing_signals_are_dropped_and_the_weights_rescaled(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 25), chat=False, speech=False, moments=False)
    with capture_logs() as logs:
        await meter.on_energy(energy_after(290.0))

    by_start = {p.window_start: p for p in await points(database)}
    assert sorted(by_start) == list(range(0, 250, 10))
    for p in by_start.values():
        assert set(p.components) == {"audio_energy"}
        assert p.components["audio_energy"]["weight"] == pytest.approx(1.0)
    assert not [
        e for e in logs if e["event"] == "hype.signal_late" and e["signal"] == "audio_energy"
    ]


async def test_a_signal_that_is_not_there_yet_is_logged_as_late(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 25), speech=False, moments=False)
    await seed_late_transcript(database, stream_pk)
    with capture_logs() as logs:
        await meter.on_energy(energy_after(290.0))

    late = {e["signal"] for e in logs if e["event"] == "hype.signal_late"}
    assert {"speech_pace", "moment_density"} <= late
    assert "chat_rate" not in late
    assert len(await starts(database)) == 25


async def seed_late_transcript(database: AsyncEngine, pk: uuid.UUID) -> None:
    async with database.begin() as conn:
        await conn.execute(
            insert(TranscriptRow).values(
                stream_id=pk,
                capture_id=CAPTURE_ID,
                seq=1000,
                stream_time_start=9000.0,
                stream_time_end=9005.0,
                text="much later",
                has_speech=True,
            )
        )


async def test_chat_that_was_unavailable_drops_chat_not_the_window(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 22))
    async with database.begin() as conn:
        await conn.execute(
            update(ChatRow)
            .where(ChatRow.window_start == 200)
            .values(chat_available=False, message_count=0)
        )
    await meter.on_energy(energy_after(250.0))

    by_start = {p.window_start: p for p in await points(database)}
    assert "chat_rate" not in by_start[200].components
    assert "chat_burst" not in by_start[200].components
    assert "audio_energy" in by_start[200].components
    assert "chat_rate" in by_start[190].components


async def test_a_stream_with_nothing_yet_makes_no_point(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await meter.on_energy(energy_after(500.0))
    assert await points(database) == []


async def test_an_unregistered_stream_fails_so_the_message_is_retried(
    database: AsyncEngine, meter: HypeMeter
) -> None:
    with pytest.raises(Exception, match="no streams row"):
        await meter.on_chat(chat_window(0))


async def test_the_consume_loop_scores_from_all_three_inputs_and_survives_redelivery(
    database: AsyncEngine,
    stream_pk: uuid.UUID,
    meter: HypeMeter,
    redis: Any,
    settings: Settings,
) -> None:
    await seed(database, stream_pk, range(0, 22))
    stop = asyncio.Event()
    loop = asyncio.create_task(consume_hype(redis, meter, settings, stop, "test"))

    async def send() -> None:
        await publish(
            redis,
            PERCEPTION_CHAT,
            "ChatWindow",
            f"{STREAM_ID}:chat:210",
            chat_window(210),
            settings.bus,
        )
        await publish(
            redis,
            PERCEPTION_ENERGY,
            "AudioEnergy",
            f"{STREAM_ID}:{CAPTURE_ID}:50:energy",
            energy_after(255.0),
            settings.bus,
        )
        await publish(
            redis,
            PERCEPTION_TRANSCRIPT,
            "TranscriptChunk",
            f"{STREAM_ID}:{CAPTURE_ID}:50:t",
            TranscriptChunk(
                stream_id=STREAM_ID,
                capture_id=CAPTURE_ID,
                seq=50,
                stream_time_start=250.0,
                stream_time_end=255.0,
                text="x",
                has_speech=True,
                created_at="2026-12-09T00:00:00Z",
            ),
            settings.bus,
        )
        await publish(
            redis, CAPTURE_ENDED, "CaptureEnded", f"{CAPTURE_ID}:ended", ended(43), settings.bus
        )

    await send()
    for _ in range(100):
        if len(await points(database)) >= 22:
            break
        await asyncio.sleep(0.1)
    before = [(p.id, p.window_start, p.score) for p in await points(database)]
    await send()
    await asyncio.sleep(1.0)
    stop.set()
    await loop

    assert len(before) >= 22
    assert [(p.id, p.window_start, p.score) for p in await points(database)] == before
    assert await redis.xlen("stakeout.understanding.dlq") == 0


async def test_moment_density_is_missing_until_the_fuser_has_reached_the_window(
    database: AsyncEngine, stream_pk: uuid.UUID, meter: HypeMeter
) -> None:
    await seed(database, stream_pk, range(0, 22), moments=False)
    async with database.begin() as conn:
        await conn.execute(
            insert(FuserRun).values(stream_id=stream_pk, capture_id=CAPTURE_ID, window_last_seq=29)
        )
    with capture_logs() as logs:
        await meter.on_energy(energy_after(250.0))

    by_start = {p.window_start: p for p in await points(database)}
    assert sorted(by_start) == list(range(0, 220, 10))
    reached = [w for w in by_start if w < 150]
    behind = [w for w in by_start if w >= 150]
    for w in reached:
        assert "moment_density" in by_start[w].components
    for w in behind:
        components = by_start[w].components
        assert "moment_density" not in components
        assert "speech_pace" in components
        assert sum(c["weight"] for c in components.values()) == pytest.approx(1.0)
    late = {
        e["window_start"]
        for e in logs
        if e["event"] == "hype.signal_late" and e["signal"] == "moment_density"
    }
    assert late == set(behind)
