import asyncio
from typing import Any

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from triggers_support import CAPTURE_ID, STREAM_ID, FakeVerifier, Seeded, alert_rows, published

from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import (
    Stream,
    Trigger,
)
from stakeout_shared.models import Models
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import RedisSettings, Settings, TriggersSettings
from stakeout_triggers import cascade as cascade_module
from stakeout_triggers.alerts import fire
from stakeout_triggers.cascade import (
    Cascade,
)

pytestmark = pytest.mark.integration


async def test_a_confident_yes_fires_one_alert_with_a_deep_link(
    seeded: Seeded, cascade: Cascade, database: AsyncEngine, redis: Redis
) -> None:
    trigger = await seeded.trigger("price")
    for seq in range(20):
        await cascade.on_chunk(await seeded.chunk(seq, "talk"))
    chunk = await seeded.chunk(20, "the price is out")

    await cascade.on_chunk(chunk)

    [alert] = await alert_rows(database)
    assert (alert.user_id, alert.stream_id, alert.trigger_id) == (
        seeded.user,
        seeded.stream,
        trigger,
    )
    assert (alert.kind, alert.capture_id, alert.seq, alert.stream_time) == (
        "trigger",
        CAPTURE_ID,
        20,
        100.0,
    )
    assert (alert.title, alert.context, alert.quote) == (
        "Someone says price",
        "price is said",
        "price",
    )
    assert alert.deep_link == "https://www.youtube.com/watch?v=abc123&t=70s"
    assert alert.decision == {"stage": "verifier", "confidence": 0.9}
    assert alert.source_created_at == chunk.created_at
    [message] = await published(redis)
    assert (message.alert_id, message.user_id, message.stream_id, message.kind) == (
        str(alert.id),
        str(seeded.user),
        STREAM_ID,
        "trigger",
    )
    assert (message.stream_time, message.created_at) == (100.0, alert.created_at)


async def test_a_redelivery_after_a_crash_before_publishing_publishes_the_stored_alert(
    seeded: Seeded,
    database: AsyncEngine,
    models: Models,
    fake: FakeVerifier,
    redis: Redis,
    settings: Settings,
) -> None:
    await seeded.trigger("price")
    chunk = await seeded.chunk(0, "the price is out")
    down = create_redis(RedisSettings(url="redis://127.0.0.1:1/0"))

    with pytest.raises(RedisConnectionError):
        await Cascade(database, models, TriggersSettings(), down, settings.bus).on_chunk(chunk)
    await down.aclose()
    assert await published(redis) == []

    await Cascade(database, models, TriggersSettings(), redis, settings.bus).on_chunk(chunk)

    [alert] = await alert_rows(database)
    [message] = await published(redis)
    assert message.alert_id == str(alert.id)
    assert len(fake.calls) == 1


async def test_the_message_says_whether_the_stored_alert_is_quiet(
    seeded: Seeded, cascade: Cascade, database: AsyncEngine, redis: Redis
) -> None:
    await seeded.trigger("price")
    chunk = await seeded.chunk(0, "the price is out")
    await cascade.on_chunk(chunk)
    async with database.begin() as conn:
        await conn.execute(update(AlertRow).values(quiet=True))

    await cascade.on_chunk(chunk)

    assert [message.quiet for message in await published(redis)] == [False, True]


async def test_a_crash_between_storing_the_decision_and_firing_still_alerts(
    seeded: Seeded,
    cascade: Cascade,
    database: AsyncEngine,
    fake: FakeVerifier,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seeded.trigger("price")
    chunk = await seeded.chunk(0, "the price is out")

    async def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("worker stopped")

    with monkeypatch.context() as patched:
        patched.setattr(cascade_module, "fire", crash)
        with pytest.raises(RuntimeError):
            await cascade.on_chunk(chunk)
    assert len(await seeded.evaluations()) == 1
    assert await alert_rows(database) == []

    await cascade.on_chunk(chunk)

    assert len(await alert_rows(database)) == 1
    assert len(fake.calls) == 1


@pytest.mark.parametrize("kind", ["one_shot", "repeating"])
async def test_one_event_heard_in_two_chunks_alerts_once(
    seeded: Seeded, cascade: Cascade, database: AsyncEngine, redis: Redis, kind: str
) -> None:
    await seeded.trigger("price", kind=kind, cooldown_s=120)

    await cascade.on_chunk(await seeded.chunk(0, "the price is out"))
    await cascade.on_chunk(await seeded.chunk(1, "yes that price"))

    assert len(await alert_rows(database)) == 1
    assert len(await published(redis)) == 1


async def test_a_repeating_trigger_fires_again_after_its_cooldown(
    seeded: Seeded, cascade: Cascade, database: AsyncEngine
) -> None:
    trigger = await seeded.trigger("price", kind="repeating", cooldown_s=120)

    await cascade.on_chunk(await seeded.chunk(0, "price"))
    await cascade.on_chunk(await seeded.chunk(24, "price"))

    assert [a.seq for a in await alert_rows(database)] == [0, 24]
    async with database.connect() as conn:
        status, last = (
            await conn.execute(
                select(Trigger.status, Trigger.last_fired_stream_time).where(Trigger.id == trigger)
            )
        ).one()
    assert (status, last) == ("active", 120.0)


@pytest.mark.parametrize("kind", ["one_shot", "repeating"])
async def test_concurrent_fire_attempts_make_one_alert(
    seeded: Seeded, database: AsyncEngine, kind: str
) -> None:
    trigger = await seeded.trigger("price", kind=kind, cooldown_s=120)
    chunks = [await seeded.chunk(seq, "price") for seq in range(8)]
    async with AsyncSession(database) as db:
        stream = await db.scalar(select(Stream))
    assert stream is not None

    fired = await asyncio.gather(
        *(
            fire(
                database,
                stream,
                chunk,
                trigger,
                settings=TriggersSettings(),
                stage="verifier",
                confidence=0.9,
                headline="stub",
                quote="price",
            )
            for chunk in chunks
        )
    )

    assert len([a for a in fired if a is not None]) == 1
    assert len(await alert_rows(database)) == 1
