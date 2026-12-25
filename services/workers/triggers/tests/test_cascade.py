import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine
from triggers_support import (
    CAPTURE_ID,
    EXCERPT,
    TRIGGER_LINE,
    FakeVerifier,
    Seeded,
    answer,
    verdicts,
)

from stakeout_shared.bus import PERCEPTION_TRANSCRIPT, publish
from stakeout_shared.db import (
    ModelCall,
)
from stakeout_shared.models import Models, ModelUnavailableError
from stakeout_shared.models.base import ProviderError
from stakeout_shared.settings import Settings, TriggersSettings
from stakeout_testing.support import wait_until
from stakeout_triggers.cascade import (
    VERIFIER_PROMPT,
    Cascade,
    consume_cascade,
)

pytestmark = pytest.mark.integration


async def test_a_passing_chunk_stores_the_verifiers_decision(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, database: AsyncEngine
) -> None:
    trigger = await seeded.trigger("price")
    missed = await seeded.trigger("guest")
    chunk = await seeded.chunk(0, "the price is four hundred")

    await cascade.on_chunk(chunk)

    [row] = await seeded.evaluations()
    assert (row.stream_id, row.capture_id, row.seq, row.stream_time_start) == (
        seeded.stream,
        CAPTURE_ID,
        0,
        0.0,
    )
    assert verdicts(row, "prefilter") == {trigger: "pass"}
    assert verdicts(row) == {trigger: "yes"}
    assert str(missed) not in json.dumps(row.decisions)
    assert row.decisions[-1] == {
        "trigger_id": str(trigger),
        "stage": "verifier",
        "decision": "yes",
        "confidence": 0.9,
        "reason": "stub",
        "evidence_quote": "price",
        "headline": "price is said",
    }
    async with database.connect() as conn:
        call = (await conn.execute(select(ModelCall))).one()
    assert row.model_call_ids == [call.id]
    assert (call.role, call.stream_id, call.prompt_version) == (
        "verifier",
        seeded.stream,
        VERIFIER_PROMPT.ref,
    )
    [(system, prompt)] = fake.calls
    assert system == VERIFIER_PROMPT.system
    assert "guest" not in prompt


async def test_a_redelivered_chunk_makes_no_second_call(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    await seeded.trigger("price")
    chunk = await seeded.chunk(0, "the price is out")

    await cascade.on_chunk(chunk)
    await cascade.on_chunk(chunk)

    assert len(fake.calls) == 1
    assert len(await seeded.evaluations()) == 1


@pytest.mark.parametrize("status", ["draft", "paused", "fired", "expired", "deleted"])
async def test_only_active_triggers_are_evaluated(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, status: str
) -> None:
    await seeded.trigger("price", status=status)

    await cascade.on_chunk(await seeded.chunk(0, "the price is out"))

    assert fake.calls == []
    assert await seeded.evaluations() == []


async def test_a_word_spoken_once_passes_once_and_the_excerpt_is_the_last_30_seconds(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    cascade.settings = TriggersSettings(sweep_s=0)
    await seeded.trigger("price")
    texts = ["an old remark", "one", "two", "three", "four", "five", "the price is out"]
    texts += ["more talk", "and more"]

    for seq, text in enumerate(texts):
        await cascade.on_chunk(await seeded.chunk(seq, text))

    [row] = await seeded.evaluations()
    assert row.seq == 6
    [(_, prompt)] = fake.calls
    excerpt = EXCERPT.search(prompt)
    assert excerpt
    assert excerpt.group(1).split("\n")[0].endswith("one")
    assert "an old remark" not in prompt


async def test_every_30_seconds_all_triggers_are_checked_without_a_keyword(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    failed = await seeded.trigger("happened", keywords=["technical difficulties"])
    guest = await seeded.trigger("guest")
    wild = await seeded.trigger("wild", keywords=[], min_hype=70)
    texts = ["here it comes", "uh-oh", "I don't know what happened", "moving on", "so", ""]

    for seq, text in enumerate(texts):
        chunk = await seeded.chunk(seq, text)
        await cascade.on_chunk(chunk)
    await cascade.on_chunk(chunk)

    [row] = await seeded.evaluations()
    assert row.seq == 5
    assert verdicts(row) == {failed: "yes", guest: "no"}
    assert str(wild) not in json.dumps(row.decisions)
    assert len(fake.calls) == 1


async def test_a_sweep_skips_silence_and_triggers_still_cooling_down(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    await seeded.trigger("price", kind="repeating", cooldown_s=120, last_fired_stream_time=20.0)
    for seq in range(6):
        await cascade.on_chunk(await seeded.chunk(seq, "small talk"))
    await seeded.trigger("guest")
    for seq in range(6, 12):
        await cascade.on_chunk(await seeded.chunk(seq, ""))

    assert fake.calls == []


async def test_a_phrase_across_two_chunks_passes_on_the_second(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    await seeded.trigger("acme", keywords=["brought to you by"])

    for seq, text in enumerate(["this is brought to", "you by acme", "thanks"]):
        await cascade.on_chunk(await seeded.chunk(seq, text))

    assert [row.seq for row in await seeded.evaluations()] == [1]


async def test_min_hype_passes_on_the_latest_hype_point(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    trigger = await seeded.trigger("wild", keywords=[], min_hype=70)

    await cascade.on_chunk(await seeded.chunk(0, "nothing yet"))
    await seeded.hype(0, 90)
    await seeded.hype(10, 40)
    await cascade.on_chunk(await seeded.chunk(4, "calm again"))
    await seeded.hype(20, 70)
    await cascade.on_chunk(await seeded.chunk(5, "oh wow"))

    [row] = await seeded.evaluations()
    assert (row.seq, verdicts(row, "prefilter")) == (5, {trigger: "pass"})


# the chunk runs from 100 s to 105 s
@pytest.mark.parametrize(
    ("window_start", "passes"), [(20, False), (30, True), (100, True), (110, False)]
)
async def test_min_hype_ignores_a_point_that_is_stale_or_ahead_of_the_chunk(
    seeded: Seeded, cascade: Cascade, window_start: int, passes: bool
) -> None:
    await seeded.trigger("wild", keywords=[], min_hype=70)
    await seeded.hype(window_start, 90)

    await cascade.on_chunk(await seeded.chunk(20, "oh wow"))

    assert bool(await seeded.evaluations()) is passes


async def test_a_repeating_trigger_in_cooldown_costs_no_call(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    await seeded.trigger("price", kind="repeating", cooldown_s=120, last_fired_stream_time=0.0)

    await cascade.on_chunk(await seeded.chunk(23, "price"))
    assert fake.calls == []
    await cascade.on_chunk(await seeded.chunk(24, "price"))
    assert len(fake.calls) == 1


async def test_more_triggers_than_fit_one_call_are_split(
    seeded: Seeded,
    database: AsyncEngine,
    models: Models,
    fake: FakeVerifier,
    redis: Redis,
    settings: Settings,
) -> None:
    triggers = {await seeded.trigger("price") for _ in range(5)}

    await Cascade(database, models, TriggersSettings(max_per_call=2), redis, settings.bus).on_chunk(
        await seeded.chunk(0, "the price")
    )

    assert [len(TRIGGER_LINE.findall(prompt)) for _, prompt in fake.calls] == [2, 2, 1]
    [row] = await seeded.evaluations()
    assert len(row.model_call_ids) == 3
    assert verdicts(row) == dict.fromkeys(triggers, "yes")


async def test_answers_are_checked_against_what_was_asked_and_said(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    spaced = await seeded.trigger("price", created_at=datetime(2026, 1, 1, tzinfo=UTC))
    invented = await seeded.trigger("price", created_at=datetime(2026, 1, 2, tzinfo=UTC))
    unquoted = await seeded.trigger("price", created_at=datetime(2026, 1, 3, tzinfo=UTC))
    unanswered = await seeded.trigger("price", created_at=datetime(2026, 1, 4, tzinfo=UTC))
    fake.answers = [
        {
            "results": [
                answer("t1", "yes", "  The PRICE   is\nout ", confidence=1.7),
                answer("t2", "yes", "it costs nothing"),
                answer("t3", "yes", ""),
                answer("t9", "yes", "price"),
            ]
        }
    ]
    await seeded.chunk(0, "so the price")

    await cascade.on_chunk(await seeded.chunk(1, "is out now"))
    assert fake.calls == []
    await cascade.on_chunk(await seeded.chunk(2, "the price is out"))

    [row] = await seeded.evaluations()
    assert verdicts(row) == {
        spaced: "yes",
        invented: "unsure",
        unquoted: "unsure",
        unanswered: "unsure",
    }
    confidence = {
        uuid.UUID(d["trigger_id"]): d["confidence"]
        for d in row.decisions
        if d["stage"] == "verifier"
    }
    assert confidence == {spaced: 1.0, invented: 0.9, unquoted: 0.9, unanswered: 0.0}


async def test_a_failed_verifier_stores_nothing_so_the_chunk_is_retried(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier
) -> None:
    await seeded.trigger("price")
    chunk = await seeded.chunk(0, "the price")
    fake.answers = [ProviderError("down")]

    with pytest.raises(ModelUnavailableError):
        await cascade.on_chunk(chunk)
    assert await seeded.evaluations() == []

    await cascade.on_chunk(chunk)
    assert len(await seeded.evaluations()) == 1


async def test_the_consumer_decides_the_right_chunks_of_a_replayed_transcript(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, redis: Any, settings: Settings
) -> None:
    price = await seeded.trigger("price")
    guest = await seeded.trigger("guest")
    texts = ["hello", "the price is out", "moving on", "", "please welcome our guest", "bye"]
    chunks = [await seeded.chunk(seq, text) for seq, text in enumerate(texts)]
    for chunk in [*chunks, chunks[1]]:
        await publish(
            redis,
            PERCEPTION_TRANSCRIPT,
            "TranscriptChunk",
            f"{chunk.capture_id}:{chunk.seq}",
            chunk,
            settings.bus,
        )
    stop = asyncio.Event()
    task = asyncio.create_task(consume_cascade(redis, cascade, settings, stop, "t"))
    handled = False

    async def drained() -> None:
        nonlocal handled
        while not handled:
            [group] = await redis.xinfo_groups(PERCEPTION_TRANSCRIPT) or [{}]
            handled = group.get("lag") == 0 and group.get("pending") == 0
            await asyncio.sleep(0.01)

    watcher = asyncio.create_task(drained())
    await wait_until(lambda: handled)
    stop.set()
    await asyncio.gather(task, watcher)

    rows = await seeded.evaluations()
    assert {row.seq: verdicts(row) for row in rows} == {1: {price: "yes"}, 4: {guest: "yes"}}
    assert len(fake.calls) == 2
