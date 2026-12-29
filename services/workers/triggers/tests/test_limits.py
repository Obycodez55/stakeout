import asyncio
import itertools
import uuid
from collections.abc import Sequence
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from triggers_support import Seeded, alert_rows, published

from stakeout_contracts import Alert, TranscriptChunk
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import Follow, Stream, User
from stakeout_shared.settings import TriggersSettings
from stakeout_shared.telegram_link import LinkOutcome, create_link_code, link_telegram
from stakeout_triggers.alerts import fire
from stakeout_triggers.cascade import Cascade

pytestmark = pytest.mark.integration


class Firing:
    def __init__(self, seeded: Seeded, stream: Stream) -> None:
        self.seeded = seeded
        self.stream = stream
        self._chunks: dict[int, asyncio.Future[TranscriptChunk]] = {}

    async def trigger(self, word: str = "price") -> uuid.UUID:
        return await self.seeded.trigger(word, kind="repeating")

    async def __call__(self, trigger: uuid.UUID, at: float) -> Alert | None:
        seq = int(at // 5)
        if seq not in self._chunks:
            self._chunks[seq] = asyncio.ensure_future(self.seeded.chunk(seq, "price"))
        return await fire(
            self.seeded.engine,
            self.stream,
            await self._chunks[seq],
            trigger,
            settings=TriggersSettings(),
            stage="verifier",
            confidence=0.9,
            headline=None,
            quote="price",
        )

    async def quiet(self, trigger: uuid.UUID, times: Sequence[float]) -> list[bool | None]:
        fired = [await self(trigger, at) for at in times]
        return [None if alert is None else alert.quiet for alert in fired]


@pytest.fixture
async def firing(database: AsyncEngine, seeded: Seeded) -> Firing:
    async with AsyncSession(database) as db:
        stream = await db.scalar(select(Stream))
    assert stream is not None
    return Firing(seeded, stream)


def most_within(times: Sequence[float], window_s: float) -> int:
    return max((sum(start <= t < start + window_s for t in times) for start in times), default=0)


def assert_inside_every_limit(rows: Sequence[Any]) -> None:
    for trigger in {r.trigger_id for r in rows}:
        mine = [r for r in rows if r.trigger_id == trigger]
        times = sorted(r.stream_time for r in mine)
        assert all(later - earlier >= 15 for earlier, later in itertools.pairwise(times))
        assert most_within([r.stream_time for r in mine if not r.quiet], 300) <= 3
    for user in {r.user_id for r in rows}:
        loud = [r.stream_time for r in rows if r.user_id == user and not r.quiet]
        assert most_within(loud, 3600) <= 20


async def test_a_second_alert_from_one_trigger_within_15s_is_dropped(
    firing: Firing, database: AsyncEngine
) -> None:
    trigger = await firing.trigger()

    assert await firing.quiet(trigger, [100, 105, 110, 115]) == [False, None, None, False]
    assert [a.stream_time for a in await alert_rows(database)] == [100, 115]


async def test_the_gap_holds_when_the_earlier_chunk_is_handled_later(firing: Firing) -> None:
    trigger = await firing.trigger()

    assert await firing.quiet(trigger, [100, 90, 85]) == [False, None, False]


async def test_the_fourth_notification_of_a_trigger_in_5_minutes_is_quiet(firing: Firing) -> None:
    trigger = await firing.trigger()

    assert await firing.quiet(trigger, [0, 60, 120, 180]) == [False, False, False, True]


async def test_quiet_alerts_do_not_count_as_notifications(firing: Firing) -> None:
    trigger = await firing.trigger()

    said = await firing.quiet(trigger, [0, 60, 120, 180, 240, 300, 360])

    assert said == [False, False, False, True, True, False, False]


@pytest.mark.parametrize(
    ("earlier", "at", "quiet"),
    [
        ([120, 180, 240], 0, True),
        ([120, 180, 300], 0, False),
        ([0, 250, 280], 150, True),
        ([0, 60, 600], 330, False),
    ],
)
async def test_the_trigger_limit_counts_alerts_on_both_sides(
    firing: Firing, earlier: list[float], at: float, quiet: bool
) -> None:
    trigger = await firing.trigger()
    assert await firing.quiet(trigger, earlier) == [False, False, False]

    assert await firing.quiet(trigger, [at]) == [quiet]


async def test_the_21st_notification_to_one_person_from_one_stream_in_an_hour_is_quiet(
    firing: Firing, database: AsyncEngine
) -> None:
    triggers = [await firing.trigger(f"word{i}") for i in range(7)]
    async with database.begin() as conn:
        other = await conn.scalar(insert(User).values(telegram_user_id=2).returning(User.id))
        assert other is not None
        await conn.execute(insert(Follow).values(user_id=other, stream_id=firing.stream.id))
    theirs = await Seeded(database, firing.stream.id, other).trigger("other", kind="repeating")

    fired = [await firing(triggers[i % 7], i * 20) for i in range(22)]

    assert [a.quiet for a in fired if a is not None] == [False] * 20 + [True] * 2
    assert await firing.quiet(theirs, [445]) == [False]
    assert await firing.quiet(triggers[0], [3600]) == [False]


async def test_a_one_time_trigger_notifies_over_the_persons_limit_and_counts_towards_it(
    firing: Firing,
) -> None:
    triggers = [await firing.trigger(f"word{i}") for i in range(7)]
    for i in range(19):
        await firing(triggers[i % 7], i * 20)
    first, second = [await firing.seeded.trigger(word) for word in ("launch", "landing")]

    assert await firing.quiet(first, [400]) == [False]
    assert await firing.quiet(triggers[6], [420]) == [True]
    assert await firing.quiet(second, [440]) == [False]


async def test_the_person_limit_counts_later_alerts_when_an_earlier_chunk_arrives(
    firing: Firing,
) -> None:
    triggers = [await firing.trigger(f"word{i}") for i in range(7)]
    for i in range(20):
        await firing(triggers[i % 7], 4000 + i * 20)

    assert await firing.quiet(triggers[6], [500]) == [False]
    assert await firing.quiet(triggers[6], [1000]) == [True]


async def test_unprompted_alerts_do_not_count_towards_a_persons_limit(
    firing: Firing, database: AsyncEngine
) -> None:
    async with database.begin() as conn:
        for window in range(20):
            await conn.execute(
                insert(AlertRow).values(
                    user_id=firing.seeded.user,
                    stream_id=firing.stream.id,
                    kind="hype",
                    hype_window_start=window,
                    stream_time=window,
                    title="hype",
                    decision={},
                    source_created_at=firing.stream.created_at,
                )
            )

    assert await firing.quiet(await firing.trigger(), [100]) == [False]


async def test_a_redelivery_returns_the_stored_alert_and_uses_none_of_a_limit(
    firing: Firing, database: AsyncEngine
) -> None:
    trigger = await firing.trigger()
    first = await firing(trigger, 0)
    assert await firing(trigger, 5) is None

    assert [await firing(trigger, 0) for _ in range(3)] == [first] * 3
    assert await firing(trigger, 5) is None
    assert await firing.quiet(trigger, [60, 120, 180]) == [False, False, True]
    assert await firing.quiet(trigger, [180, 0]) == [True, False]
    assert len(await alert_rows(database)) == 4


async def test_concurrent_triggers_of_one_person_share_the_limit(
    firing: Firing, database: AsyncEngine
) -> None:
    triggers = [await firing.trigger(f"word{i}") for i in range(30)]

    await asyncio.gather(*(firing(trigger, 100) for trigger in triggers))

    rows = await alert_rows(database)
    assert sorted(r.quiet for r in rows) == [False] * 20 + [True] * 10


async def test_concurrent_chunks_of_one_trigger_keep_the_gap(
    firing: Firing, database: AsyncEngine
) -> None:
    trigger = await firing.trigger()

    await asyncio.gather(*(firing(trigger, at) for at in range(0, 60, 5)))

    assert_inside_every_limit(await alert_rows(database))


async def test_alerts_fired_during_an_account_merge_still_share_one_limit(
    firing: Firing, database: AsyncEngine
) -> None:
    triggers = [await firing.trigger(f"word{i}") for i in range(30)]
    async with database.begin() as conn:
        web = await conn.scalar(insert(User).values(email="a@b.test").returning(User.id))
    assert web is not None
    code, _ = await create_link_code(database, web)

    merged, fired = await asyncio.gather(
        link_telegram(database, code, 1, 1),
        asyncio.gather(*(firing(trigger, 100) for trigger in triggers)),
    )

    assert merged.outcome is LinkOutcome.MERGED
    assert all(alert is not None for alert in fired)
    rows = await alert_rows(database)
    assert {r.user_id for r in rows} == {web}
    assert sorted(r.quiet for r in rows) == [False] * 20 + [True] * 10


async def test_a_forced_flood_stays_inside_every_limit_and_saves_the_rest_quietly(
    seeded: Seeded, cascade: Cascade, database: AsyncEngine, redis: Redis
) -> None:
    words = [f"word{i}" for i in range(10)]
    for word in words:
        await seeded.trigger(word, kind="repeating")
    chunks = [await seeded.chunk(seq, " ".join(words)) for seq in range(120)]

    # Every other chunk first, so half of them arrive behind alerts already made.
    for chunk in chunks[::2] + chunks[1::2]:
        await cascade.on_chunk(chunk)

    rows = await alert_rows(database)
    assert_inside_every_limit(rows)
    # For each of the 10 triggers, one every 20s up to 580s and one more at 595s, all kept.
    assert len(rows) == 310
    assert sum(not r.quiet for r in rows) == 20
    said = await published(redis)
    assert {m.alert_id: m.quiet for m in said} == {str(r.id): r.quiet for r in rows}

    for chunk in chunks:
        await cascade.on_chunk(chunk)
    assert {r.id: r.quiet for r in await alert_rows(database)} == {r.id: r.quiet for r in rows}
