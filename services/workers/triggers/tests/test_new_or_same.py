import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine
from triggers_support import (
    CAPTURE_ID,
    FakeVerifier,
    Seeded,
    alert_rows,
    answer,
    published,
    said,
)

from stakeout_contracts import TranscriptChunk
from stakeout_shared.db import Alert
from stakeout_shared.models import Models
from stakeout_shared.settings import Settings, TriggersSettings
from stakeout_triggers.cascade import Cascade

pytestmark = pytest.mark.integration


async def add_alert(
    database: AsyncEngine,
    seeded: Seeded,
    trigger: uuid.UUID,
    at: float,
    *,
    quote: str = "the price was out",
    headline: str | None = "The price is out",
    seq: int | None = None,
) -> None:
    async with database.begin() as conn:
        await conn.execute(
            insert(Alert).values(
                user_id=seeded.user,
                stream_id=seeded.stream,
                kind="trigger",
                trigger_id=trigger,
                capture_id=CAPTURE_ID,
                seq=int(at // 5) if seq is None else seq,
                stream_time=at,
                title="t",
                context=headline,
                quote=quote,
                decision={},
                source_created_at=datetime.now(UTC),
            )
        )


async def repeating(seeded: Seeded, word: str = "price", **values: Any) -> uuid.UUID:
    return await seeded.trigger(word, kind="repeating", **values)


async def times(database: AsyncEngine) -> list[float]:
    return sorted(row.stream_time for row in await alert_rows(database))


# the 30 s sweep would pass chunks these tests mean to leave unmatched
NO_SWEEP = TriggersSettings(sweep_s=0)


async def play(cascade: Cascade, seeded: Seeded, texts: dict[int, str]) -> list[TranscriptChunk]:
    chunks = []
    for seq, text in texts.items():
        chunks.append(await seeded.chunk(seq, text))
        await cascade.on_chunk(chunks[-1])
    return chunks


def checked_at(rows: list[Any], stage: str = "verifier") -> list[int]:
    return [row.seq for row in rows if any(d["stage"] == stage for d in row.decisions)]


# the alert is at 100 s, the chunk at 200 s is inside the double-check period
@pytest.mark.parametrize(
    ("first", "second", "alerts", "confirms"),
    [
        (True, True, 1, 1),
        (True, False, 0, 1),
        (True, None, 0, 1),
        (None, True, 1, 1),
        (None, False, 0, 1),
        (None, None, 0, 1),
        (False, True, 0, 0),
    ],
)
async def test_soon_after_an_alert_both_models_have_to_call_it_new(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    first: bool | None,
    second: bool | None,
    alerts: int,
    confirms: int,
) -> None:
    await add_alert(database, seeded, await repeating(seeded), 100)
    fake.answers = [said("yes", 0.95, new=first)]
    strong.answers = [said("yes", 0.9, new=second)]

    await play(cascade, seeded, {40: "the price"})

    assert len(await alert_rows(database)) == 1 + alerts
    assert len(strong.calls) == confirms


# the alert is at 100 s, the chunk at 500 s is past the double-check period
@pytest.mark.parametrize(
    ("first", "second", "alerts", "confirms"),
    [
        (True, None, 1, 0),
        (False, None, 0, 0),
        (None, None, 1, 1),
        (None, True, 1, 1),
        (None, False, 0, 1),
    ],
)
async def test_later_the_verifier_is_enough_and_the_confirmer_decides_what_it_leaves_out(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    first: bool | None,
    second: bool | None,
    alerts: int,
    confirms: int,
) -> None:
    await add_alert(database, seeded, await repeating(seeded), 100)
    fake.answers = [said("yes", 0.95, new=first)]
    strong.answers = [said("yes", 0.9, new=second)]

    await play(cascade, seeded, {100: "the price"})

    assert len(await alert_rows(database)) == 1 + alerts
    assert len(strong.calls) == confirms


@pytest.mark.parametrize(("newly", "alerts"), [(True, [0.0, 20.0]), (False, [0.0])])
async def test_an_alert_from_another_worker_meanwhile_has_the_chunk_judged_again(
    seeded: Seeded,
    cascade: Cascade,
    strong: FakeVerifier,
    database: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    newly: bool,
    alerts: list[float],
) -> None:
    trigger = await repeating(seeded)
    strong.answers = [said("yes", 0.95, new=newly)]
    fire = cascade._fire

    async def beaten(*args: Any) -> bool:
        if not await alert_rows(database):
            await add_alert(database, seeded, trigger, 0)
        return await fire(*args)

    monkeypatch.setattr(cascade, "_fire", beaten)

    await play(cascade, seeded, {4: "the price"})

    assert await times(database) == alerts
    [(_, prompt)] = strong.calls
    assert "t1 [0:00:00] The price is out" in prompt


async def test_with_nothing_to_compare_against_the_new_answer_is_ignored(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, database: AsyncEngine
) -> None:
    await repeating(seeded)
    fake.answers = [said("yes", 0.95, new=False)]

    await play(cascade, seeded, {40: "the price"})

    assert await times(database) == [200.0]


@pytest.mark.parametrize("mode", ["event", "mention"])
async def test_the_models_see_the_last_30_minutes_of_alerts_at_most_10(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, database: AsyncEngine, mode: str
) -> None:
    trigger = await repeating(seeded, mode=mode)
    # the chunk starts at 2400 s, so the one at 500 s is older than 30 minutes
    await add_alert(database, seeded, trigger, 500, quote="too old")
    for i in range(11):
        await add_alert(database, seeded, trigger, 700 + i * 100, quote=f"said {i}")

    await play(cascade, seeded, {480: "the price"})

    [(_, prompt)] = fake.calls
    block = prompt.split('<alerted untrusted="true">\n')[1].split("\n</alerted>")[0]
    lines = block.splitlines()
    assert len(lines) == 10
    assert lines[0] == "t1 [0:13:20] The price is out | said 1"
    assert lines[-1] == "t1 [0:28:20] The price is out | said 10"
    assert "too old" not in prompt
    assert prompt.count("The price is out") == 10


async def test_after_an_alert_a_trigger_is_judged_once_every_30_seconds(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
) -> None:
    await repeating(seeded)
    fake.answers = [said("yes", 0.95)]
    fake.answers += [said("no", 0.9)] * 4

    await play(cascade, seeded, {seq: "the price" for seq in range(19)})

    assert checked_at(await seeded.evaluations()) == [0, 6, 12, 18]
    assert len(fake.calls) == 4


async def test_a_match_between_two_checks_is_judged_with_the_speech_after_them(
    seeded: Seeded,
    models: Models,
    database: AsyncEngine,
    redis: Redis,
    settings: Settings,
    fake: FakeVerifier,
) -> None:
    await repeating(seeded)
    await repeating(seeded, "guest")
    fake.answers = [
        {"results": [answer("t1", "yes", "price"), answer("t2", "yes", "guest")]},
    ]

    def worker() -> Cascade:
        return Cascade(database, models, NO_SWEEP, redis, settings.bus)

    texts = {0: "price and guest", 1: "the price, the guest"} | {s: "so" for s in range(2, 6)}
    await play(worker(), seeded, texts)
    assert len(fake.calls) == 1
    fake.answers = [{"results": [answer("t1", "no", ""), answer("t2", "no", "")]}]
    await play(worker(), seeded, {6: "anyway"})

    assert len(fake.calls) == 2
    prompt = fake.calls[1][1]
    assert "the price, the guest" in prompt and '"id": "t2"' in prompt
    await play(worker(), seeded, {seq: "nothing" for seq in range(7, 15)})
    assert len(fake.calls) == 2


async def test_a_waiting_match_is_judged_before_silence_carries_it_out_of_reach(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    await repeating(seeded)
    cascade.settings = NO_SWEEP
    fake.answers = [said("yes", 0.95), said("no", 0.9)]

    await play(cascade, seeded, {0: "the price", 1: "price again"} | {s: "" for s in range(2, 6)})
    assert len(fake.calls) == 1
    await play(cascade, seeded, {6: ""})

    assert len(fake.calls) == 2
    assert "price again" in fake.calls[1][1]


async def test_before_any_alert_every_match_is_judged(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    await repeating(seeded)
    fake.answers = [said("no", 0.9)] * 3

    await play(cascade, seeded, {seq: "the price" for seq in range(3)})

    assert len(fake.calls) == 3


async def test_excitement_triggers_are_spaced_the_same_way(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, database: AsyncEngine
) -> None:
    await add_alert(database, seeded, await repeating(seeded, "wild", keywords=[], min_hype=70), 0)
    await seeded.hype(0, 90)
    fake.answers = [said("no", 0.9)] * 2

    await play(cascade, seeded, {seq: "oh wow" for seq in range(1, 9)})

    assert checked_at(await seeded.evaluations()) == [1, 7]


async def test_a_chunk_handled_late_is_spaced_from_the_checks_after_it(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, database: AsyncEngine
) -> None:
    await add_alert(database, seeded, await repeating(seeded), 0)
    fake.answers = [said("no", 0.9)] * 2

    chunks = [await seeded.chunk(seq, "the price") for seq in range(1, 12)]
    by_seq = {chunk.seq: chunk for chunk in chunks}
    for seq in (5, 4, 11):
        await cascade.on_chunk(by_seq[seq])

    assert checked_at(await seeded.evaluations()) == [5, 11]
    assert "the price" in fake.calls[1][1]


async def test_a_redelivered_chunk_asks_no_model_again_and_alerts_once(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    redis: Redis,
) -> None:
    await repeating(seeded)

    chunks = await play(cascade, seeded, {0: "the price", 1: "the price"})
    for chunk in chunks * 2:
        await cascade.on_chunk(chunk)

    assert await times(database) == [0.0]
    assert (len(fake.calls), len(strong.calls)) == (1, 0)
    assert {message.alert_id for message in await published(redis)} == {
        str(row.id) for row in await alert_rows(database)
    }
    fake.answers = [said("no", 0.9)]
    await play(cascade, seeded, {6: "so"})
    assert len(fake.calls) == 2


class Crash(Exception):
    pass


async def test_a_verdict_stored_before_a_crash_is_confirmed_if_an_alert_came_since(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = await repeating(seeded)
    fake.answers = [said("yes", 0.95, new=True)]
    strong.answers = [said("yes", 0.9, new=False)]
    chunk = await seeded.chunk(10, "the price")

    async def crash(*_: object) -> None:
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr(cascade, "_act", crash)
        with pytest.raises(Crash):
            await cascade.on_chunk(chunk)
    await add_alert(database, seeded, trigger, 30)

    await cascade.on_chunk(chunk)

    assert await times(database) == [30.0]
    assert (len(fake.calls), len(strong.calls)) == (1, 1)


@pytest.mark.parametrize(("new", "alerts"), [(True, [0.0, 30.0, 50.0]), (False, [0.0, 30.0])])
async def test_an_alert_the_confirmer_missed_has_it_asked_once_more(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    new: bool,
    alerts: list[float],
) -> None:
    trigger = await repeating(seeded)
    await add_alert(database, seeded, trigger, 0)
    fake.answers = [said("yes", 0.95, new=True)]
    strong.answers = [said("yes", 0.9, new=True), said("yes", 0.9, new=new)]
    chunk = await seeded.chunk(10, "the price")

    async def crash(*_: object) -> None:
        raise Crash

    with monkeypatch.context() as patched:
        patched.setattr(cascade, "_fire_confirmed", crash)
        with pytest.raises(Crash):
            await cascade.on_chunk(chunk)
    await add_alert(database, seeded, trigger, 30, quote="the second price")

    await cascade.on_chunk(chunk)
    await cascade.on_chunk(chunk)

    assert await times(database) == alerts
    assert (len(fake.calls), len(strong.calls)) == (1, 2)
    assert "the second price" not in strong.calls[0][1]
    assert "the second price" in strong.calls[1][1]


async def test_an_alert_made_while_the_confirmer_decides_does_not_drop_the_event(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger = await repeating(seeded)
    await add_alert(database, seeded, trigger, 0)
    fake.answers = [said("yes", 0.95, new=True)]
    strong.answers = [said("yes", 0.9, new=True)] * 3
    complete, meanwhile = strong.complete, iter([25.0, 30.0, 35.0])

    async def overtaken(*args: Any) -> Any:
        await add_alert(database, seeded, trigger, next(meanwhile))
        return await complete(*args)

    monkeypatch.setattr(strong, "complete", overtaken)
    chunk = await seeded.chunk(10, "the price")
    await cascade.on_chunk(chunk)
    await cascade.on_chunk(chunk)

    # overtaken twice, it stops asking
    assert await times(database) == [0.0, 25.0, 30.0]
    assert len(strong.calls) == 2
