import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from redis.asyncio import Redis
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_evals.collect import (
    CHAT_GROUP,
    CHAT_REPLAY_STREAM,
    SEGMENT_STREAM,
    NotReadyError,
    check_groups,
    required_groups,
)
from stakeout_evals.store import (
    chunk_to_moment_latency,
    ensure_follow,
    feedback_counts,
    final_fuser_run_exists,
    model_usage,
    stream_pk,
)
from stakeout_shared.db import (
    Alert,
    CaptureSession,
    Feedback,
    Follow,
    FuserRun,
    ModelCall,
    Moment,
    Stream,
    TranscriptChunk,
    ensure_user,
)
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings

pytestmark = pytest.mark.integration

STREAM_ID = "replay:_synthetic:r1"
BASE = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


@pytest.fixture
async def seeded(database: AsyncEngine) -> uuid.UUID:
    async with database.begin() as conn:
        pk = await conn.scalar(
            insert(Stream)
            .values(stream_id=STREAM_ID, platform="replay", url="x", status="live")
            .returning(Stream.id)
        )
        assert isinstance(pk, uuid.UUID)
        await conn.execute(insert(CaptureSession).values(id="r1", stream_id=pk, source="file"))
        for seq in range(3):
            await conn.execute(
                insert(TranscriptChunk).values(
                    stream_id=pk,
                    capture_id="r1",
                    seq=seq,
                    stream_time_start=seq * 5.0,
                    stream_time_end=seq * 5.0 + 5,
                    text="x",
                    has_speech=True,
                    created_at=BASE + timedelta(seconds=seq),
                )
            )
        run = await conn.scalar(
            insert(FuserRun)
            .values(stream_id=pk, capture_id="r1", window_last_seq=2)
            .returning(FuserRun.id)
        )
        evidence = [
            {"type": "transcript", "capture_id": "r1", "seq": 0, "stream_time": 0, "quote": "a"},
            {"type": "transcript", "capture_id": "r1", "seq": 2, "stream_time": 10, "quote": "b"},
        ]
        await conn.execute(
            insert(Moment).values(
                stream_id=pk,
                stream_time_start=0,
                stream_time_end=5,
                kind="scene",
                title="t",
                detail="d",
                evidence=evidence,
                confidence=0.5,
                fuser_run_id=run,
                created_at=BASE + timedelta(seconds=9),
            )
        )
        calls = [
            ("fuser", "ollama", "q", 100, 10, Decimal("0.5"), "ok", pk),
            ("fuser", "ollama", "q", 100, 10, Decimal("0.5"), "error", pk),
            ("stt", "mlx", "w", None, None, None, "ok", pk),
            ("fuser", "ollama", "q", None, None, None, "ok", None),
        ]
        for role, provider, model, tokens_in, tokens_out, cost, outcome, owner in calls:
            await conn.execute(
                insert(ModelCall).values(
                    stream_id=owner,
                    role=role,
                    provider=provider,
                    model=model,
                    input_tokens=tokens_in,
                    output_tokens=tokens_out,
                    cost_usd=cost,
                    latency_ms=5,
                    outcome=outcome,
                )
            )
    return pk


async def test_the_stream_is_found_by_its_replay_id(
    database: AsyncEngine, seeded: uuid.UUID
) -> None:
    assert await stream_pk(database, STREAM_ID) == seeded
    assert await stream_pk(database, "replay:_synthetic:nope") is None


async def test_the_final_fuser_run_is_matched_on_capture_and_last_seq(
    database: AsyncEngine, seeded: uuid.UUID
) -> None:
    assert await final_fuser_run_exists(database, seeded, "r1", 2) is True
    assert await final_fuser_run_exists(database, seeded, "r1", 5) is False
    assert await final_fuser_run_exists(database, seeded, "other", 2) is False


async def test_model_usage_groups_calls_by_role_and_model(
    database: AsyncEngine, seeded: uuid.UUID
) -> None:
    usage = {(u.role, u.model): u for u in await model_usage(database, seeded)}
    fuser = usage[("fuser", "q")]
    assert (fuser.calls, fuser.errors, fuser.unpriced_calls) == (2, 1, 0)
    assert Decimal(fuser.cost_usd) == Decimal("1.0")
    assert (fuser.input_tokens, fuser.output_tokens) == (200, 20)
    stt = usage[("stt", "w")]
    assert (stt.calls, stt.unpriced_calls, Decimal(stt.cost_usd)) == (1, 1, Decimal(0))


async def test_model_usage_without_a_stream_counts_every_call(
    database: AsyncEngine, seeded: uuid.UUID
) -> None:
    async with database.begin() as conn:
        await conn.execute(
            insert(ModelCall).values(
                role="compiler",
                provider="anthropic",
                model="c",
                latency_ms=1,
                outcome="ok",
                cost_usd=Decimal("0.25"),
            )
        )
    everything = {u.role for u in await model_usage(database)}
    assert {"compiler", "fuser", "stt"} <= everything


async def test_latency_runs_from_the_newest_cited_chunk_to_the_moment(
    database: AsyncEngine, seeded: uuid.UUID
) -> None:
    assert await chunk_to_moment_latency(database, seeded) == [7.0]


async def test_the_eval_user_follows_with_automatic_and_hype_alerts_on(
    database: AsyncEngine, seeded: uuid.UUID
) -> None:
    user = uuid.uuid4()
    await ensure_user(database, user)

    await ensure_follow(database, user, seeded)
    await ensure_follow(database, user, seeded)

    async with database.connect() as conn:
        follows = (await conn.execute(select(Follow.auto_alerts, Follow.hype_alerts))).all()
    assert [tuple(row) for row in follows] == [(True, True)]


async def test_feedback_is_counted_by_alert_kind(database: AsyncEngine, seeded: uuid.UUID) -> None:
    assert await feedback_counts(database) == []
    votes = [("trigger", 1), ("trigger", 1), ("trigger", -1), ("hype", -1)]
    for n, (kind, rating) in enumerate(votes):
        user = uuid.uuid4()
        await ensure_user(database, user)
        async with database.begin() as conn:
            alert = await conn.scalar(
                insert(Alert)
                .values(
                    user_id=user,
                    stream_id=seeded,
                    kind=kind,
                    stream_time=n,
                    title="t",
                    decision={},
                    source_created_at=BASE,
                )
                .returning(Alert.id)
            )
            await conn.execute(
                insert(Feedback).values(
                    user_id=user, alert_id=alert, rating=rating, channel="telegram"
                )
            )

    counts = {c.kind: (c.up, c.down) for c in await feedback_counts(database)}

    assert counts == {"hype": (0, 1), "trigger": (2, 1)}


async def test_groups_without_a_consumer_refuse_clearly(settings: Settings) -> None:
    redis: Redis = create_redis(settings.redis)
    try:
        with pytest.raises(NotReadyError, match="just dev") as info:
            await check_groups(redis, required_groups(chat=True))
        assert SEGMENT_STREAM in str(info.value)

        for stream, group in required_groups(chat=True):
            await redis.xgroup_create(stream, group, id="0", mkstream=True)
            await redis.xgroup_createconsumer(stream, group, "worker-1")
        await check_groups(redis, required_groups(chat=True))

        await redis.xgroup_delconsumer(CHAT_REPLAY_STREAM, CHAT_GROUP, "worker-1")
        with pytest.raises(NotReadyError, match=CHAT_GROUP):
            await check_groups(redis, required_groups(chat=True))
        await check_groups(redis, required_groups(chat=False))
    finally:
        await redis.aclose()


def test_the_eval_waits_for_every_handler_that_can_raise_an_alert() -> None:
    groups = required_groups(chat=False)

    assert {
        ("stakeout.perception.transcript", "triggers-cascade"),
        ("stakeout.understanding.hype", "triggers-hype"),
        ("stakeout.understanding.hype", "triggers-auto"),
        ("stakeout.understanding.moment", "triggers-auto"),
    } <= set(groups)
