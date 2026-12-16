import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import Alert, TranscriptChunk
from stakeout_shared.bus import ALERTS, PERCEPTION_TRANSCRIPT, publish
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import (
    CaptureSession,
    Follow,
    HypePoint,
    ModelCall,
    Stream,
    Trigger,
    TriggerEvaluation,
    User,
)
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.models import Models, ModelUnavailableError
from stakeout_shared.models.base import Completion, Message, ProviderError, Usage
from stakeout_shared.models.config import load_models_file, resolve_roles
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import RedisSettings, Settings, TriggersSettings
from stakeout_testing.support import wait_until
from stakeout_triggers import cascade as cascade_module
from stakeout_triggers.alerts import expire_ended, fire
from stakeout_triggers.cascade import VERIFIER_PROMPT, VERIFIER_ROLE, Cascade, consume_cascade

pytestmark = pytest.mark.integration

STREAM_ID = "yt:abc123"
CAPTURE_ID = "cap-1"
EXCERPT = re.compile(r"<transcript[^>]*>\n(.*)\n</transcript>", re.DOTALL)
TRIGGER_LINE = re.compile(r'^\{"id".*\}$', re.MULTILINE)


class FakeVerifier:
    """Says yes to a trigger whose question ends in a word the excerpt contains."""

    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str]] = []
        self.answers: list[Any] = []

    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion:
        prompt = messages[-1]["content"]
        self.calls.append((system, prompt))
        answer: Any = self.answers.pop(0) if self.answers else self._answer(prompt)
        if isinstance(answer, Exception):
            raise answer
        return Completion(json.dumps(answer), Usage(900, 80))

    def _answer(self, prompt: str) -> dict[str, Any]:
        excerpt = EXCERPT.search(prompt)
        assert excerpt
        results = []
        for line in TRIGGER_LINE.findall(prompt):
            asked = json.loads(line)
            word = asked["question"].rstrip("?").split()[-1]
            found = word in excerpt.group(1)
            results.append(
                {
                    "id": asked["id"],
                    "decision": "yes" if found else "no",
                    "confidence": 0.9,
                    "reason": "stub",
                    "evidence_quote": word if found else "",
                }
            )
        return {"results": results}

    async def aclose(self) -> None:
        pass


@pytest.fixture
def fake() -> FakeVerifier:
    return FakeVerifier()


@pytest.fixture
def models(database: AsyncEngine, fake: FakeVerifier) -> Models:
    models_file = load_models_file()
    chains = resolve_roles(models_file, "local", {}, [VERIFIER_ROLE])
    return Models(chains, models_file, {"ollama": fake}, database)


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
def cascade(database: AsyncEngine, models: Models, redis: Redis, settings: Settings) -> Cascade:
    return Cascade(database, models, TriggersSettings(), redis, settings.bus)


async def published(redis: Redis) -> list[Alert]:
    entries: Any = await redis.xrange(ALERTS)
    return [Alert.model_validate_json(fields[b"data"]) for _, fields in entries]


async def alert_rows(engine: AsyncEngine) -> list[Any]:
    async with engine.connect() as conn:
        return list(await conn.execute(select(AlertRow).order_by(AlertRow.id)))


class Seeded:
    def __init__(self, engine: AsyncEngine, stream: uuid.UUID, user: uuid.UUID) -> None:
        self.engine = engine
        self.stream = stream
        self.user = user

    async def trigger(
        self, word: str, *, status: str = "active", kind: str = "one_shot", **values: Any
    ) -> uuid.UUID:
        compiled = {
            "summary": f"Someone says {word}",
            "keywords": values.pop("keywords", [word]),
            "patterns": values.pop("patterns", []),
            "verifier_question": f"Does the speaker say {word}?",
            "min_hype": values.pop("min_hype", None),
        }
        async with self.engine.begin() as conn:
            pk = await conn.scalar(
                insert(Trigger)
                .values(
                    user_id=self.user,
                    stream_id=self.stream,
                    text=word,
                    compiled=compiled,
                    compiler_version="1",
                    kind=kind,
                    status=status,
                    **values,
                )
                .returning(Trigger.id)
            )
        assert isinstance(pk, uuid.UUID)
        return pk

    async def chunk(self, seq: int, text: str) -> TranscriptChunk:
        start = seq * 5.0
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(TranscriptRow).values(
                    stream_id=self.stream,
                    capture_id=CAPTURE_ID,
                    seq=seq,
                    stream_time_start=start,
                    stream_time_end=start + 5.0,
                    text=text,
                    has_speech=bool(text),
                )
            )
        return TranscriptChunk(
            stream_id=STREAM_ID,
            capture_id=CAPTURE_ID,
            seq=seq,
            stream_time_start=start,
            stream_time_end=start + 5.0,
            text=text,
            has_speech=bool(text),
            created_at=datetime.now(UTC),
        )

    async def hype(self, window_start: int, score: int) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(HypePoint).values(
                    stream_id=self.stream,
                    window_start=window_start,
                    window_end=window_start + 10,
                    score=score,
                    components={},
                )
            )

    async def evaluations(self) -> list[Any]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(select(TriggerEvaluation).order_by(TriggerEvaluation.seq))
            return list(rows)


@pytest.fixture
async def seeded(database: AsyncEngine) -> Seeded:
    async with database.begin() as conn:
        stream = await conn.scalar(
            insert(Stream)
            .values(
                stream_id=STREAM_ID,
                platform="youtube",
                url="https://x",
                status="live",
                broadcast_started_at=datetime.now(UTC),
            )
            .returning(Stream.id)
        )
        user = await conn.scalar(insert(User).values(telegram_user_id=1).returning(User.id))
        assert isinstance(stream, uuid.UUID) and isinstance(user, uuid.UUID)
        await conn.execute(
            insert(CaptureSession).values(id=CAPTURE_ID, stream_id=stream, source="file")
        )
        await conn.execute(insert(Follow).values(user_id=user, stream_id=stream))
    return Seeded(database, stream, user)


def verdicts(row: Any, stage: str = "verifier") -> dict[uuid.UUID, str]:
    return {uuid.UUID(d["trigger_id"]): d["decision"] for d in row.decisions if d["stage"] == stage}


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
    await cascade.on_chunk(await seeded.chunk(1, "calm again"))
    await seeded.hype(20, 70)
    await cascade.on_chunk(await seeded.chunk(2, "oh wow"))

    [row] = await seeded.evaluations()
    assert (row.seq, verdicts(row, "prefilter")) == (2, {trigger: "pass"})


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


def answer(id: str, decision: str, quote: str, confidence: float = 0.9) -> dict[str, Any]:
    return {
        "id": id,
        "decision": decision,
        "confidence": confidence,
        "reason": "r",
        "evidence_quote": quote,
    }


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
    assert (alert.title, alert.context, alert.quote) == ("Someone says price", "stub", "price")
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
                stage="verifier",
                confidence=0.9,
                reason="stub",
                quote="price",
            )
            for chunk in chunks
        )
    )

    assert len([a for a in fired if a is not None]) == 1
    assert len(await alert_rows(database)) == 1


@pytest.mark.parametrize(
    ("confidence", "alerts"), [(0.85, 1), (0.84, 0), (0.5, 0)], ids=["at", "below", "far below"]
)
async def test_only_a_yes_at_the_fire_confidence_fires(
    seeded: Seeded,
    cascade: Cascade,
    fake: FakeVerifier,
    database: AsyncEngine,
    confidence: float,
    alerts: int,
) -> None:
    await seeded.trigger("price")
    fake.answers = [
        {
            "results": [
                {
                    "id": "t1",
                    "decision": "yes",
                    "confidence": confidence,
                    "reason": "stub",
                    "evidence_quote": "price",
                }
            ]
        }
    ]

    await cascade.on_chunk(await seeded.chunk(0, "the price is out"))

    assert len(await alert_rows(database)) == alerts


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

    await expire_ended(database, grace_s=60)
    assert (await trigger_statuses(database))[active] == "active"

    await end_stream(database, seconds_ago=61)
    await expire_ended(database, grace_s=60)
    await expire_ended(database, grace_s=60)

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
    await end_stream(database, seconds_ago=3600)
    chunk = await seeded.chunk(0, "the price is out")

    await expire_ended(database, grace_s=60)
    await cascade.on_chunk(chunk)

    assert len(await alert_rows(database)) == 1
    assert (await trigger_statuses(database))[trigger] == "fired"
