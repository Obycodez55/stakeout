import asyncio
import json
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from typing import Any, Literal

import structlog
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import TranscriptChunk
from stakeout_shared.bus import PERCEPTION_TRANSCRIPT, consume
from stakeout_shared.db import (
    TRIGGER_ACTIVE,
    TRIGGER_REPEATING,
    HypePoint,
    Stream,
    Trigger,
    TriggerEvaluation,
)
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.models import Models
from stakeout_shared.settings import BusSettings, Settings, TriggersSettings
from stakeout_triggers.alerts import fire, publish_alert
from stakeout_triggers.prefilter import matches_new_text

STAGE = "triggers"
GROUP = f"{STAGE}-cascade"
VERIFIER_ROLE = "verifier"
VERIFIER_TOKENS = 3000
CONFIRMER_ROLE = "confirmer"
CONFIRMER_TOKENS = 3000
BOUNDARY_WINDOW_S = 10.0
MAX_IN_FLIGHT = 4
MAX_CONFIRMS_IN_FLIGHT = 4

log = structlog.get_logger("stakeout.triggers.cascade")


class StreamNotRegisteredError(Exception):
    pass


@dataclass(frozen=True)
class Prompt:
    ref: str
    system: str


def _load_prompt(path: Path) -> Prompt:
    match = re.fullmatch(r"---\nversion: (\S+)\n---\n(.*)", path.read_text(), re.DOTALL)
    if match is None:
        raise ValueError(f"{path} has no version front matter")
    return Prompt(f"{path.stem}@{match.group(1)}", match.group(2).strip())


VERIFIER_PROMPT = _load_prompt(Path(__file__).with_name("verifier.md"))
CONFIRMER_PROMPT = _load_prompt(Path(__file__).with_name("confirmer.md"))


class Verdict(BaseModel):
    id: str
    decision: Literal["yes", "no", "unsure"]
    confidence: float
    reason: str
    evidence_quote: str


class VerifierOutput(BaseModel):
    results: list[Verdict]


def _clock(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}"


def _normalized(text: str) -> str:
    return " ".join(text.casefold().split())


def build_prompt(
    stream: Stream, triggers: dict[str, Trigger], excerpt: Sequence[tuple[float, str]]
) -> str:
    questions = "\n".join(
        json.dumps({"id": alias, "question": t.compiled["verifier_question"]})
        for alias, t in triggers.items()
    )
    lines = "\n".join(f"[{_clock(start)}] {text}" for start, text in excerpt)
    return (
        f"Stream: {stream.title or 'untitled'} ({stream.url})\n\n"
        f"Questions:\n{questions}\n\n"
        f'<transcript untrusted="true">\n{lines}\n</transcript>'
    )


def _excerpt(
    earlier: Sequence[TranscriptRow], chunk: TranscriptChunk, context_s: float
) -> list[tuple[float, str]]:
    since = chunk.stream_time_end - context_s
    excerpt = [(c.stream_time_start, c.text) for c in earlier if c.stream_time_end > since]
    if chunk.has_speech:
        excerpt.append((chunk.stream_time_start, chunk.text))
    return excerpt


async def _earlier(
    db: AsyncSession, stream: uuid.UUID, chunk: TranscriptChunk, context_s: float
) -> list[TranscriptRow]:
    rows = await db.scalars(
        select(TranscriptRow)
        .where(
            TranscriptRow.stream_id == stream,
            TranscriptRow.capture_id == chunk.capture_id,
            TranscriptRow.seq < chunk.seq,
            TranscriptRow.stream_time_end > chunk.stream_time_end - context_s,
            TranscriptRow.has_speech,
        )
        .order_by(TranscriptRow.seq)
    )
    return list(rows)


def _decision(stage: str, trigger: Trigger, verdict: Verdict | None, said: str) -> dict[str, Any]:
    if verdict is None:
        decision, confidence, reason, quote = "unsure", 0.0, f"the {stage} gave no answer", ""
    else:
        decision, reason, quote = verdict.decision, verdict.reason, verdict.evidence_quote
        confidence = min(1.0, max(0.0, verdict.confidence))
        needle = _normalized(quote)
        if decision == "yes" and not (needle and needle in said):
            log.info("cascade.quote_not_found", stage=stage, trigger_id=str(trigger.id))
            decision = "unsure"
    return {
        "trigger_id": str(trigger.id),
        "stage": stage,
        "decision": decision,
        "confidence": confidence,
        "reason": reason,
        "evidence_quote": quote,
    }


def _prefilter_pass(trigger: Trigger) -> dict[str, Any]:
    return {
        "trigger_id": str(trigger.id),
        "stage": "prefilter",
        "decision": "pass",
        "confidence": None,
        "reason": None,
        "evidence_quote": None,
    }


class Cascade:
    def __init__(
        self,
        engine: AsyncEngine,
        models: Models,
        settings: TriggersSettings,
        redis: Redis,
        bus: BusSettings,
    ) -> None:
        self.engine = engine
        self.models = models
        self.settings = settings
        self.redis = redis
        self.bus = bus
        self._confirms = asyncio.Semaphore(MAX_CONFIRMS_IN_FLIGHT)

    async def on_chunk(self, chunk: TranscriptChunk) -> None:
        with structlog.contextvars.bound_contextvars(capture_id=chunk.capture_id, seq=chunk.seq):
            async with AsyncSession(self.engine) as db:
                stream = await db.scalar(select(Stream).where(Stream.stream_id == chunk.stream_id))
                if stream is None:
                    raise StreamNotRegisteredError(f"stream {chunk.stream_id!r} has no streams row")
                stored = await self._decisions(db, stream.id, chunk)
                if stored is not None:
                    log.info("cascade.already_evaluated")
                    await self._act(stream, chunk, stored)
                    return
                triggers = list(
                    await db.scalars(
                        select(Trigger)
                        .where(Trigger.stream_id == stream.id, Trigger.status == TRIGGER_ACTIVE)
                        .order_by(Trigger.created_at, Trigger.id)
                    )
                )
                if not triggers:
                    return
                context_s = max(self.settings.verifier_context_s, BOUNDARY_WINDOW_S)
                earlier = await _earlier(db, stream.id, chunk, context_s)
                passed = await self._prefilter(db, stream.id, triggers, earlier, chunk)
            if not passed:
                return
            await self._verify(stream, chunk, passed, earlier)
            async with AsyncSession(self.engine) as db:
                stored = await self._decisions(db, stream.id, chunk)
            await self._act(stream, chunk, stored or [])

    async def _decisions(
        self, db: AsyncSession, stream: uuid.UUID, chunk: TranscriptChunk
    ) -> list[dict[str, Any]] | None:
        return await db.scalar(
            select(TriggerEvaluation.decisions).where(
                TriggerEvaluation.stream_id == stream,
                TriggerEvaluation.capture_id == chunk.capture_id,
                TriggerEvaluation.seq == chunk.seq,
            )
        )

    async def _act(
        self, stream: Stream, chunk: TranscriptChunk, decisions: list[dict[str, Any]]
    ) -> None:
        confirmed = {d["trigger_id"]: d for d in decisions if d["stage"] == "confirmer"}
        escalated: list[uuid.UUID] = []
        for d in decisions:
            if d["stage"] != "verifier":
                continue
            yes = d["decision"] == "yes"
            if yes and d["confidence"] >= self.settings.fire_confidence:
                await self._fire(stream, chunk, d)
            elif yes or (
                d["decision"] == "unsure" and d["confidence"] >= self.settings.escalate_confidence
            ):
                if d["trigger_id"] in confirmed:
                    await self._fire_confirmed(stream, chunk, confirmed[d["trigger_id"]])
                else:
                    escalated.append(uuid.UUID(d["trigger_id"]))
        if escalated:
            await self._confirm(stream, chunk, escalated)

    async def _confirm(
        self, stream: Stream, chunk: TranscriptChunk, escalated: list[uuid.UUID]
    ) -> None:
        context_s = self.settings.confirmer_context_s
        async with AsyncSession(self.engine) as db:
            triggers = list(
                await db.scalars(
                    select(Trigger)
                    .where(Trigger.id.in_(escalated), Trigger.status == TRIGGER_ACTIVE)
                    .order_by(Trigger.created_at, Trigger.id)
                )
            )
            excerpt = _excerpt(await _earlier(db, stream.id, chunk, context_s), chunk, context_s)
        # Every call runs to its own end, so one failure doesn't discard the others' answers.
        outcomes = await asyncio.gather(
            *(self._confirm_one(stream, chunk, t, excerpt) for t in triggers),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome

    async def _confirm_one(
        self,
        stream: Stream,
        chunk: TranscriptChunk,
        trigger: Trigger,
        excerpt: Sequence[tuple[float, str]],
    ) -> None:
        async with self._confirms:
            result = await self.models.generate_structured(
                CONFIRMER_ROLE,
                build_prompt(stream, {"t1": trigger}, excerpt),
                VerifierOutput,
                system=CONFIRMER_PROMPT.system,
                prompt_version=CONFIRMER_PROMPT.ref,
                stream_id=stream.id,
                max_tokens=CONFIRMER_TOKENS,
            )
        verdict = next((v for v in result.value.results if v.id == "t1"), None)
        said = _normalized(" ".join(text for _, text in excerpt))
        decision = _decision("confirmer", trigger, verdict, said)
        stored = await self._store_confirmation(stream, chunk, decision, result.model_call_id)
        await self._fire_confirmed(stream, chunk, stored)

    async def _store_confirmation(
        self,
        stream: Stream,
        chunk: TranscriptChunk,
        decision: dict[str, Any],
        call_id: uuid.UUID | None,
    ) -> dict[str, Any]:
        async with AsyncSession(self.engine) as db, db.begin():
            row = (
                await db.scalars(
                    select(TriggerEvaluation)
                    .where(
                        TriggerEvaluation.stream_id == stream.id,
                        TriggerEvaluation.capture_id == chunk.capture_id,
                        TriggerEvaluation.seq == chunk.seq,
                    )
                    .with_for_update()
                )
            ).one()
            for stored in row.decisions:
                if (stored["stage"], stored["trigger_id"]) == ("confirmer", decision["trigger_id"]):
                    return stored
            row.decisions = [*row.decisions, decision]
            if call_id is not None:
                row.model_call_ids = [*row.model_call_ids, call_id]
        return decision

    async def _fire_confirmed(
        self, stream: Stream, chunk: TranscriptChunk, d: dict[str, Any]
    ) -> None:
        if d["decision"] == "yes" and d["confidence"] >= self.settings.confirm_confidence:
            await self._fire(stream, chunk, d)

    async def _fire(self, stream: Stream, chunk: TranscriptChunk, d: dict[str, Any]) -> None:
        alert = await fire(
            self.engine,
            stream,
            chunk,
            uuid.UUID(d["trigger_id"]),
            stage=d["stage"],
            confidence=d["confidence"],
            reason=d["reason"],
            quote=d["evidence_quote"],
        )
        if alert is not None:
            await publish_alert(self.redis, self.bus, alert)

    async def _prefilter(
        self,
        db: AsyncSession,
        stream: uuid.UUID,
        triggers: Sequence[Trigger],
        earlier: Sequence[TranscriptRow],
        chunk: TranscriptChunk,
    ) -> list[Trigger]:
        boundary = chunk.stream_time_end - BOUNDARY_WINDOW_S
        before = " ".join(c.text for c in earlier if c.stream_time_end > boundary)
        hype: int | None = None
        if any(t.compiled.get("min_hype") is not None for t in triggers):
            hype = await db.scalar(
                select(HypePoint.score)
                .where(
                    HypePoint.stream_id == stream,
                    HypePoint.window_start < chunk.stream_time_end,
                    HypePoint.window_end
                    >= chunk.stream_time_start - self.settings.min_hype_max_age_s,
                )
                .order_by(HypePoint.window_start.desc())
                .limit(1)
            )
        passed = []
        for trigger in triggers:
            if (
                trigger.kind == TRIGGER_REPEATING
                and trigger.last_fired_stream_time is not None
                and chunk.stream_time_start < trigger.last_fired_stream_time + trigger.cooldown_s
            ):
                continue
            min_hype = trigger.compiled.get("min_hype")
            excited = min_hype is not None and hype is not None and hype >= min_hype
            if excited or matches_new_text(
                before,
                chunk.text,
                trigger.compiled.get("keywords", []),
                trigger.compiled.get("patterns", []),
            ):
                passed.append(trigger)
        return passed

    async def _verify(
        self,
        stream: Stream,
        chunk: TranscriptChunk,
        passed: Sequence[Trigger],
        earlier: Sequence[TranscriptRow],
    ) -> None:
        excerpt = _excerpt(earlier, chunk, self.settings.verifier_context_s)
        said = _normalized(" ".join(text for _, text in excerpt))
        decisions = [_prefilter_pass(t) for t in passed]
        call_ids: list[uuid.UUID] = []
        for batch in batched(passed, self.settings.max_per_call):
            asked = {f"t{i}": trigger for i, trigger in enumerate(batch, 1)}
            result = await self.models.generate_structured(
                VERIFIER_ROLE,
                build_prompt(stream, asked, excerpt),
                VerifierOutput,
                system=VERIFIER_PROMPT.system,
                prompt_version=VERIFIER_PROMPT.ref,
                stream_id=stream.id,
                max_tokens=VERIFIER_TOKENS,
            )
            if result.model_call_id is not None:
                call_ids.append(result.model_call_id)
            verdicts = {v.id: v for v in result.value.results}
            decisions += [
                _decision("verifier", t, verdicts.get(alias), said) for alias, t in asked.items()
            ]
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(TriggerEvaluation)
                .values(
                    stream_id=stream.id,
                    capture_id=chunk.capture_id,
                    seq=chunk.seq,
                    stream_time_start=chunk.stream_time_start,
                    decisions=decisions,
                    model_call_ids=call_ids,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        TriggerEvaluation.stream_id,
                        TriggerEvaluation.capture_id,
                        TriggerEvaluation.seq,
                    ]
                )
            )
        log.info("cascade.evaluated", passed=len(passed), calls=len(call_ids))


async def consume_cascade(
    redis: Redis, cascade: Cascade, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await consume(
        redis,
        stage=STAGE,
        stream=PERCEPTION_TRANSCRIPT,
        group=GROUP,
        consumer=consumer,
        model=TranscriptChunk,
        handler=cascade.on_chunk,
        bus=settings.bus,
        stop=stop,
        key=lambda chunk: chunk.stream_id,
        max_in_flight=MAX_IN_FLIGHT,
    )
