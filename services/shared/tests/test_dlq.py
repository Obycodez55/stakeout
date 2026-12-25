from collections.abc import AsyncIterator
from typing import Any

import pytest

from stakeout_shared.bus import dlq_stream, publish
from stakeout_shared.dlq import apply_redrive, plan_redrive, read_entries, stage_counts
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import BusSettings, Settings

pytestmark = pytest.mark.integration

STAGE = "test"
SOURCE = "stakeout.test.ping"
BUS = BusSettings()


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


async def dead_letter(redis: Any, msg_id: str, **extra: str) -> str:
    fields = {
        "type": "Ping",
        "id": msg_id,
        "data": '{"stream_id": "s", "n": 1}',
        "error": "boom",
        "stage": STAGE,
        "deliveries": "5",
        "failed_at": "2026-01-02T03:04:05+00:00",
        "source_stream": SOURCE,
        **extra,
    }
    return str((await redis.xadd(dlq_stream(STAGE), fields)).decode())


async def test_redrive_republishes_the_original_message_once_and_removes_the_entry(
    redis: Any,
) -> None:
    entry_id = await dead_letter(redis, "m1")
    entries = await read_entries(redis, STAGE)
    plan = plan_redrive(entries, entry_ids=[entry_id], select_all=False)

    assert await apply_redrive(redis, STAGE, plan, BUS) == 1

    [(_, sent)] = await redis.xrange(SOURCE)
    assert sent == {b"type": b"Ping", b"id": b"m1", b"data": b'{"stream_id": "s", "n": 1}'}
    assert await redis.xlen(dlq_stream(STAGE)) == 0

    again = plan_redrive(await read_entries(redis, STAGE), entry_ids=[entry_id], select_all=False)
    assert again.missing == [entry_id]
    assert await apply_redrive(redis, STAGE, again, BUS) == 0
    assert await redis.xlen(SOURCE) == 1


async def test_redrive_all_with_a_type_leaves_other_entries_in_the_dlq(redis: Any) -> None:
    await dead_letter(redis, "m1")
    await dead_letter(redis, "m2", type="Pong")
    plan = plan_redrive(
        await read_entries(redis, STAGE), entry_ids=[], select_all=True, type="Ping"
    )

    assert await apply_redrive(redis, STAGE, plan, BUS) == 1

    assert [e.id for e in await read_entries(redis, STAGE)] == ["m2"]
    assert await redis.xlen(SOURCE) == 1


async def test_an_entry_without_source_stream_is_redriven_to_the_given_stream(
    redis: Any,
) -> None:
    await redis.xadd(dlq_stream(STAGE), {"type": "Ping", "id": "old", "data": "{}", "error": "x"})
    entries = await read_entries(redis, STAGE)
    skipped = plan_redrive(entries, entry_ids=[], select_all=True)
    assert await apply_redrive(redis, STAGE, skipped, BUS) == 0
    assert await redis.xlen(dlq_stream(STAGE)) == 1

    forced = plan_redrive(entries, entry_ids=[], select_all=True, stream=SOURCE)
    assert await apply_redrive(redis, STAGE, forced, BUS) == 1
    assert await redis.xlen(SOURCE) == 1


async def test_stage_counts_lists_every_dlq(redis: Any) -> None:
    await dead_letter(redis, "m1")
    await dead_letter(redis, "m2")
    await redis.xadd(dlq_stream("other"), {"type": "X", "id": "o", "data": "{}"})
    await publish(redis, SOURCE, "Ping", "live", {"n": 1}, BUS)

    assert await stage_counts(redis) == {"other": 1, "test": 2}


async def test_read_entries_returns_newest_first_up_to_the_limit(redis: Any) -> None:
    for n in range(5):
        await dead_letter(redis, f"m{n}")
    assert [e.id for e in await read_entries(redis, STAGE, limit=2)] == ["m4", "m3"]
