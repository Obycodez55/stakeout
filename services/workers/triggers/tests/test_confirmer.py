import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine
from triggers_support import TRIGGER_LINE, FakeVerifier, Seeded, alert_rows, answer, published, said

from stakeout_shared.db import (
    ModelCall,
)
from stakeout_shared.models import Models, ModelUnavailableError
from stakeout_shared.models.base import Completion, ProviderError
from stakeout_shared.settings import Settings, TriggersSettings
from stakeout_triggers import cascade as cascade_module
from stakeout_triggers.cascade import (
    CONFIRMER_PROMPT,
    MAX_CONFIRMS_IN_FLIGHT,
    Cascade,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("decision", "confidence", "confirmed", "alerts"),
    [
        ("yes", 0.85, False, 1),
        ("yes", 0.84, True, 1),
        ("yes", 0.1, True, 1),
        ("unsure", 0.5, True, 1),
        ("unsure", 0.49, False, 0),
        ("no", 0.99, False, 0),
    ],
)
async def test_only_a_borderline_yes_or_a_confident_unsure_is_confirmed(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    decision: str,
    confidence: float,
    confirmed: bool,
    alerts: int,
) -> None:
    await seeded.trigger("price")
    fake.answers = [said(decision, confidence)]

    await cascade.on_chunk(await seeded.chunk(0, "the price is out"))

    assert len(strong.calls) == int(confirmed)
    assert len(await alert_rows(database)) == alerts


@pytest.mark.parametrize(
    ("decision", "confidence", "alerts"),
    [("yes", 0.7, 1), ("yes", 0.69, 0), ("unsure", 0.99, 0), ("no", 0.99, 0)],
)
async def test_only_a_yes_at_the_confirm_confidence_fires(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    decision: str,
    confidence: float,
    alerts: int,
) -> None:
    await seeded.trigger("price")
    fake.answers = [said("yes", 0.6)]
    strong.answers = [said(decision, confidence)]

    await cascade.on_chunk(await seeded.chunk(0, "the price is out"))

    assert len(await alert_rows(database)) == alerts


async def test_the_thresholds_come_from_settings(
    seeded: Seeded,
    database: AsyncEngine,
    models: Models,
    fake: FakeVerifier,
    strong: FakeVerifier,
    redis: Redis,
    settings: Settings,
) -> None:
    await seeded.trigger("price")
    thresholds = TriggersSettings(
        fire_confidence=0.95, escalate_confidence=0.8, confirm_confidence=0.92
    )
    cascade = Cascade(database, models, thresholds, redis, settings.bus)
    fake.answers = [said("unsure", 0.79), said("yes", 0.94)]

    await cascade.on_chunk(await seeded.chunk(0, "the price"))
    await cascade.on_chunk(await seeded.chunk(1, "the price"))

    assert len(strong.calls) == 1
    assert await alert_rows(database) == []


async def test_a_confirmed_decision_is_stored_and_fires_as_the_confirmer(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
) -> None:
    trigger = await seeded.trigger("price")
    fake.answers = [said("yes", 0.6)]

    await cascade.on_chunk(await seeded.chunk(0, "the price is out"))

    [row] = await seeded.evaluations()
    assert [d["stage"] for d in row.decisions] == ["prefilter", "verifier", "confirmer"]
    assert row.decisions[-1] == {
        "trigger_id": str(trigger),
        "stage": "confirmer",
        "decision": "yes",
        "confidence": 0.9,
        "reason": "stub",
        "evidence_quote": "price",
        "headline": "price is said",
        "new": True,
        "seen": [],
    }
    async with database.connect() as conn:
        calls = list(await conn.execute(select(ModelCall).order_by(ModelCall.id)))
    assert row.model_call_ids == [c.id for c in calls]
    assert (calls[-1].role, calls[-1].stream_id, calls[-1].prompt_version) == (
        "confirmer",
        seeded.stream,
        CONFIRMER_PROMPT.ref,
    )
    [(system, _)] = strong.calls
    assert system == CONFIRMER_PROMPT.system
    [alert] = await alert_rows(database)
    assert alert.decision == {"stage": "confirmer", "confidence": 0.9}


async def test_each_escalated_trigger_is_confirmed_alone_over_a_longer_transcript(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, strong: FakeVerifier
) -> None:
    await seeded.trigger("price")
    await seeded.trigger("price")
    fake.answers = [
        {"results": [answer("t1", "yes", "price", 0.6), answer("t2", "yes", "price", 0.6)]}
    ]
    texts = ["too old", "a minute ago"] + ["talk"] * 10
    for seq, text in enumerate(texts):
        await seeded.chunk(seq, text)

    await cascade.on_chunk(await seeded.chunk(12, "the price is out"))

    assert [len(TRIGGER_LINE.findall(prompt)) for _, prompt in strong.calls] == [1, 1]
    for _, prompt in strong.calls:
        assert "a minute ago" in prompt
        assert "too old" not in prompt
    [(_, verifier_prompt)] = fake.calls
    assert "a minute ago" not in verifier_prompt


class SlowVerifier(FakeVerifier):
    def __init__(self) -> None:
        super().__init__()
        self.running = self.most = 0

    async def complete(self, *args: Any, **kwargs: Any) -> Completion:
        self.running += 1
        self.most = max(self.most, self.running)
        await asyncio.sleep(0.05)
        try:
            return await super().complete(*args, **kwargs)
        finally:
            self.running -= 1


@pytest.mark.parametrize("strong", [SlowVerifier()])
async def test_only_a_few_confirmer_calls_run_at_once(
    seeded: Seeded, cascade: Cascade, fake: FakeVerifier, strong: SlowVerifier
) -> None:
    for _ in range(MAX_CONFIRMS_IN_FLIGHT + 3):
        await seeded.trigger("price")
    fake.answers = [
        {
            "results": [
                answer(f"t{n}", "yes", "price", 0.6) for n in range(1, MAX_CONFIRMS_IN_FLIGHT + 4)
            ]
        }
    ]

    await cascade.on_chunk(await seeded.chunk(0, "the price is out"))

    assert len(strong.calls) == MAX_CONFIRMS_IN_FLIGHT + 3
    assert strong.most == MAX_CONFIRMS_IN_FLIGHT


@pytest.mark.parametrize(("quote", "alerts"), [("a minute ago", 1), ("never said", 0)])
async def test_the_confirmers_quote_is_checked_against_its_own_excerpt(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    quote: str,
    alerts: int,
) -> None:
    await seeded.trigger("price")
    await seeded.chunk(0, "a minute ago")
    fake.answers = [said("yes", 0.6)]
    strong.answers = [said("yes", 0.9, quote)]

    await cascade.on_chunk(await seeded.chunk(9, "the price is out"))

    assert len(await alert_rows(database)) == alerts


@pytest.mark.parametrize("confirmed", ["yes", "no"])
async def test_a_redelivered_chunk_makes_no_second_confirmer_call(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    redis: Redis,
    confirmed: str,
) -> None:
    await seeded.trigger("price", kind="repeating")
    fake.answers = [said("yes", 0.6)]
    strong.answers = [said(confirmed, 0.9)]
    chunk = await seeded.chunk(0, "the price is out")

    await cascade.on_chunk(chunk)
    await cascade.on_chunk(chunk)

    assert (len(fake.calls), len(strong.calls)) == (1, 1)
    assert len(await alert_rows(database)) == int(confirmed == "yes")


async def test_a_crash_between_the_verifier_and_the_confirmer_confirms_on_redelivery(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    redis: Redis,
) -> None:
    await seeded.trigger("price")
    fake.answers = [said("yes", 0.6)]
    strong.answers = [ProviderError("down")]
    chunk = await seeded.chunk(0, "the price is out")

    with pytest.raises(ModelUnavailableError):
        await cascade.on_chunk(chunk)
    assert await alert_rows(database) == []

    await cascade.on_chunk(chunk)

    assert (len(fake.calls), len(strong.calls)) == (1, 2)
    assert len(await alert_rows(database)) == 1
    assert len(await published(redis)) == 1


async def test_a_crash_between_confirming_and_firing_alerts_without_a_second_call(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seeded.trigger("price")
    fake.answers = [said("yes", 0.6)]
    chunk = await seeded.chunk(0, "the price is out")

    async def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("worker stopped")

    with monkeypatch.context() as patched:
        patched.setattr(cascade_module, "fire", crash)
        with pytest.raises(RuntimeError):
            await cascade.on_chunk(chunk)

    await cascade.on_chunk(chunk)

    assert len(strong.calls) == 1
    assert len(await alert_rows(database)) == 1


async def test_a_failing_confirmer_holds_back_neither_confident_nor_confirmed_alerts(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    strong: FakeVerifier,
    database: AsyncEngine,
) -> None:
    sure = await seeded.trigger("price", created_at=datetime(2026, 1, 1, tzinfo=UTC))
    failing = await seeded.trigger("price", created_at=datetime(2026, 1, 2, tzinfo=UTC))
    working = await seeded.trigger("price", created_at=datetime(2026, 1, 3, tzinfo=UTC))
    fake.answers = [
        {
            "results": [
                answer("t1", "yes", "price", 0.9),
                answer("t2", "yes", "price", 0.6),
                answer("t3", "yes", "price", 0.6),
            ]
        }
    ]
    strong.answers = [ProviderError("down")]
    chunk = await seeded.chunk(0, "the price is out")

    with pytest.raises(ModelUnavailableError):
        await cascade.on_chunk(chunk)
    assert {a.trigger_id for a in await alert_rows(database)} == {sure, working}

    await cascade.on_chunk(chunk)

    assert {a.trigger_id for a in await alert_rows(database)} == {sure, failing, working}
    assert len(strong.calls) == 3
