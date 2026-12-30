import uuid
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine
from triggers_support import FakeVerifier, Seeded, alert_rows, hand_out, queue, said

from stakeout_contracts import TranscriptChunk
from stakeout_shared.models import Models
from stakeout_shared.settings import Settings, TriggersSettings
from stakeout_triggers.cascade import Cascade
from stakeout_triggers.context import Alerted, conversation

pytestmark = pytest.mark.integration

# no sweep, so only the chunks a test fills are judged
QUIET = TriggersSettings(sweep_s=0)
# and no double-check period, so only the conversation is left
ONLY_CONVERSATION = TriggersSettings(sweep_s=0, double_check_s=0)


@pytest.fixture
def cascade(database: AsyncEngine, models: Models, redis: Redis, settings: Settings) -> Cascade:
    return Cascade(database, models, QUIET, redis, settings.bus)


async def mention(seeded: Seeded, **values: Any) -> uuid.UUID:
    return await seeded.trigger("price", kind="repeating", mode="mention", **values)


async def play(cascade: Cascade, seeded: Seeded, seqs: Any) -> list[TranscriptChunk]:
    chunks = []
    for seq in seqs:
        chunks.append(await seeded.chunk(seq, "the price"))
        await cascade.on_chunk(chunks[-1])
    return chunks


async def times(database: AsyncEngine) -> list[float]:
    return sorted(row.stream_time for row in await alert_rows(database))


async def judged_at(seeded: Seeded) -> list[int]:
    rows = await seeded.evaluations()
    return [row.seq for row in rows if any(d["stage"] == "verifier" for d in row.decisions)]


def same(count: int) -> list[Any]:
    return [said("yes", 0.95, new=False) for _ in range(count)]


async def test_one_conversation_gives_one_alert_and_is_judged_every_15_seconds(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
) -> None:
    await mention(seeded)
    cascade.settings = ONLY_CONVERSATION
    fake.answers = same(20)

    await play(cascade, seeded, range(30))

    assert await times(database) == [0.0]
    assert await judged_at(seeded) == list(range(0, 30, 3))
    assert strong.calls == []


@pytest.mark.parametrize(("back", "alerts"), [(23, [0.0]), (24, [0.0, 120.0])])
async def test_the_subject_coming_back_after_2_quiet_minutes_alerts_again(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    database: AsyncEngine,
    back: int,
    alerts: list[float],
) -> None:
    await mention(seeded)
    fake.answers = same(2)

    await play(cascade, seeded, [0, back])

    assert await times(database) == alerts


async def test_how_long_a_conversation_lasts_is_a_setting(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, database: AsyncEngine
) -> None:
    await mention(seeded)
    cascade.settings = TriggersSettings(sweep_s=0, conversation_end_s=60)
    fake.answers = same(2)

    await play(cascade, seeded, [0, 12])

    assert await times(database) == [0.0, 60.0]


@pytest.mark.parametrize(
    ("decision", "quote", "alerts"),
    [("yes", "price", 1), ("no", "", 2), ("unsure", "price", 2), ("yes", "not said", 2)],
)
async def test_only_a_yes_with_its_quote_keeps_a_conversation_open(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    database: AsyncEngine,
    decision: str,
    quote: str,
    alerts: int,
) -> None:
    await mention(seeded)
    between = said(decision, 0.3, quote, new=False)
    fake.answers = [*same(1), between, *same(1)]

    await play(cascade, seeded, [0, 20, 40])

    assert len(await alert_rows(database)) == alerts


@pytest.mark.parametrize(
    ("confidence", "new", "alerts"), [(0.5, False, 1), (0.49, False, 2), (0.5, None, 2)]
)
async def test_a_confident_unsure_that_is_not_new_keeps_a_conversation_open(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    confidence: float,
    new: bool | None,
    alerts: int,
) -> None:
    await mention(seeded)
    fake.answers = [*same(1), said("unsure", confidence, new=new), *same(1)]
    strong.answers = [said("no", 0.9)]

    await play(cascade, seeded, [0, 20, 40])

    assert len(await alert_rows(database)) == alerts
    assert len(strong.calls) == int(new is None)


@pytest.mark.parametrize(
    ("late_seq", "text", "alerts"),
    [(12, "the price", [0.0]), (12, "", [0.0, 120.0]), (30, "the price", [0.0, 120.0])],
)
async def test_earlier_speech_still_queued_may_be_the_same_conversation(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    database: AsyncEngine,
    redis: Redis,
    settings: Settings,
    late_seq: int,
    text: str,
    alerts: list[float],
) -> None:
    await mention(seeded)
    fake.answers = same(3)
    await play(cascade, seeded, [0])
    late = await seeded.chunk(late_seq, text)
    await queue(redis, settings, late)
    await hand_out(redis)

    await play(cascade, seeded, [24])
    await cascade.on_chunk(late)

    assert await times(database) == alerts


async def test_queued_speech_too_far_back_does_not_join_two_conversations(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    database: AsyncEngine,
    redis: Redis,
    settings: Settings,
) -> None:
    await mention(seeded)
    fake.answers = same(2)
    await play(cascade, seeded, [0])
    await queue(redis, settings, await seeded.chunk(4, "the price"))
    await hand_out(redis)

    await play(cascade, seeded, [40])

    assert await times(database) == [0.0, 200.0]


async def test_a_yes_from_the_confirmer_keeps_a_conversation_open(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
) -> None:
    await mention(seeded)
    fake.answers = [said("unsure", 0.8, new=True) for _ in range(16)]
    strong.answers = [said("yes", 0.95, new=first) for first in [True, *[False] * 15]]

    await play(cascade, seeded, range(0, 61, 4))

    assert await times(database) == [0.0]


@pytest.mark.parametrize(
    ("mode", "again", "alerts"),
    [("mention", 11, 1), ("mention", 12, 2), ("event", 4, 2)],
)
async def test_a_different_point_waits_60_seconds_in_a_mentions_conversation(
    seeded: Seeded, cascade: Cascade, database: AsyncEngine, mode: str, again: int, alerts: int
) -> None:
    await seeded.trigger("price", kind="repeating", mode=mode)

    await play(cascade, seeded, [0, again])

    assert len(await alert_rows(database)) == alerts


# chunk 80 is at 400 s: past the double-check period, inside the conversation
@pytest.mark.parametrize(
    ("first", "second", "newly", "alerts", "confirms"),
    [
        (True, "yes", True, 2, 1),
        (None, "yes", True, 2, 1),
        (True, "yes", None, 1, 1),
        (True, "yes", False, 1, 1),
        (True, "no", True, 1, 1),
        (False, "yes", True, 1, 0),
    ],
)
async def test_inside_a_conversation_a_different_point_needs_the_confirmer(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    first: bool | None,
    second: str,
    newly: bool | None,
    alerts: int,
    confirms: int,
) -> None:
    await mention(seeded)
    fake.answers = [*same(4), said("yes", 0.95, new=first)]
    strong.answers = [said(second, 0.9, new=newly)]

    await play(cascade, seeded, [0, 20, 40, 60, 80])

    assert len(await alert_rows(database)) == alerts
    assert len(strong.calls) == confirms


async def test_a_conversation_longer_than_the_alert_history_still_alerts_once(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
) -> None:
    await mention(seeded)
    fake.answers = [*same(20), said("yes", 0.95, new=True)]
    strong.answers = [said("yes", 0.9, new=False)]

    await play(cascade, seeded, range(0, 420, 20))

    assert await times(database) == [0.0]
    [(_, prompt)] = strong.calls
    assert "t1 [0:00:00]" in prompt


async def test_a_conversation_survives_a_restart_and_redelivery_asks_nothing_again(
    seeded: Seeded,
    models: Models,
    database: AsyncEngine,
    redis: Redis,
    settings: Settings,
    fake: FakeVerifier,
    strong: FakeVerifier,
) -> None:
    await mention(seeded)
    fake.answers = [*same(2), said("yes", 0.95, new=True), *same(1)]
    strong.answers = [said("yes", 0.9, new=False)]

    def worker() -> Cascade:
        return Cascade(database, models, QUIET, redis, settings.bus)

    chunks = []
    for seq in (0, 20, 40, 60):
        chunks += await play(worker(), seeded, [seq])
    for chunk in chunks * 2:
        await worker().on_chunk(chunk)

    assert await times(database) == [0.0]
    assert (len(fake.calls), len(strong.calls)) == (4, 1)


async def test_an_exciting_stretch_is_one_event_however_the_checks_answer(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    database: AsyncEngine,
) -> None:
    await seeded.trigger("price", kind="repeating", keywords=[], min_hype=70)
    for window in range(0, 310, 10):
        await seeded.hype(window, 90)
    fake.answers = [said("yes", 0.95), said("no", 0.9), *same(1)]

    await play(cascade, seeded, [0, 30, 60])

    assert await times(database) == [0.0]


# the last loud window ends at 310 s, past the double-check period
@pytest.mark.parametrize(
    ("loud_again", "newly", "alerts", "confirms"),
    [(420, True, 1, 1), (430, True, 2, 0), (430, False, 1, 0)],
)
async def test_an_exciting_stretch_ends_after_2_minutes_below_the_level(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    loud_again: int,
    newly: bool,
    alerts: int,
    confirms: int,
) -> None:
    await seeded.trigger("price", kind="repeating", keywords=[], min_hype=70)
    for window in range(0, 310, 10):
        await seeded.hype(window, 90)
    for window in range(310, loud_again, 10):
        await seeded.hype(window, 69)
    await seeded.hype(loud_again, 70)
    fake.answers = [said("yes", 0.95), said("yes", 0.95, new=newly)]
    strong.answers = [said("yes", 0.95, new=False)]

    await play(cascade, seeded, [0, loud_again // 5])

    assert len(await alert_rows(database)) == alerts
    assert len(strong.calls) == confirms


def test_a_conversation_is_the_same_whatever_order_its_times_arrive_in() -> None:
    early, late = Alerted("a", 0, "", ""), Alerted("b", 500, "", "")
    present = [(200.0, 200.0), (100.0, 100.0), (500.0, 500.0)]

    assert conversation([late, early], present, 250, 120) == [early]
    assert conversation([late, early], present, 400, 120) == [late]
    assert conversation([late, early], present, 350, 120) == []
