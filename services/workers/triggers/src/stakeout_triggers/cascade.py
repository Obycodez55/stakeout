import asyncio
import json
import re
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import batched
from pathlib import Path
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict
from redis.asyncio import Redis
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import TranscriptChunk
from stakeout_shared.bus import (
    PERCEPTION_TRANSCRIPT,
    consume,
    pending_messages,
    unhandled_messages,
)
from stakeout_shared.db import (
    ALERT_TRIGGER,
    TRIGGER_ACTIVE,
    TRIGGER_REPEATING,
    CaptureSession,
    HypePoint,
    Stream,
    Trigger,
    TriggerEvaluation,
)
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.models import Models
from stakeout_shared.settings import BusSettings, Settings, TriggersSettings
from stakeout_triggers.alerts import alert_message, fire, publish_alert
from stakeout_triggers.context import (
    Alerted,
    Context,
    History,
    Said,
    is_recent,
    load_histories,
    load_reported,
    unseen,
)
from stakeout_triggers.prefilter import matches_new_text

STAGE = "triggers"
GROUP = f"{STAGE}-cascade"
VERIFIER_ROLE = "verifier"
VERIFIER_TOKENS = 5000
CONFIRMER_ROLE = "confirmer"
CONFIRMER_TOKENS = 3000
BOUNDARY_WINDOW_S = 10.0
MAX_IN_FLIGHT = 4
MAX_CONFIRMS_IN_FLIGHT = 4
# enough either side of a chunk to hold every check that can still matter to it
NEARBY_CHUNKS = 60
HEADLINE_MAX_CHARS = 100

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


def _ask_for_new(schema: dict[str, Any]) -> None:
    schema["required"].append("new")


class Verdict(BaseModel):
    # A model may leave out any field its schema calls optional.
    model_config = ConfigDict(json_schema_extra=_ask_for_new)

    id: str
    # declaration order is the order the model writes in: its reasons come before the decision
    reason: str
    evidence_quote: str
    decision: Literal["yes", "no", "unsure"]
    confidence: float
    new: bool | None = None
    headline: str = ""


class VerifierOutput(BaseModel):
    results: list[Verdict]


def _clock(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}"


def _normalized(text: str) -> str:
    return " ".join(text.casefold().split())


def mode_of(trigger: Trigger) -> str:
    return trigger.compiled.get("mode") or "event"


def _untrusted(tag: str, lines: Sequence[str]) -> str:
    body = "\n".join(lines)
    return f'<{tag} untrusted="true">\n{body}\n</{tag}>'


def _said(said: Said) -> str:
    return f"[{_clock(said.at)}] {' '.join(said.text.split())}"


def _alerted(alias: str, alert: Alerted) -> str:
    what = " | ".join(" ".join(text.split()) for text in (alert.headline, alert.quote) if text)
    return f"{alias} [{_clock(alert.at)}] {what}"


def build_prompt(
    stream: Stream,
    triggers: dict[str, Trigger],
    excerpt: Sequence[tuple[float, str]],
    context: Context,
) -> str:
    questions = []
    alerted = []
    for alias, t in triggers.items():
        earlier = context.alerted.get(t.id, ())
        questions.append(
            json.dumps(
                {
                    "id": alias,
                    "question": t.compiled["verifier_question"],
                    "mode": mode_of(t),
                    "already_alerted": [_clock(a.at) for a in earlier],
                }
            )
        )
        alerted += [_alerted(alias, a) for a in earlier]
    blocks = [f"Stream: {stream.title or 'untitled'} ({stream.url})"]
    blocks.append("Questions:\n" + "\n".join(questions))
    for tag, lines in (
        ("reported", [_said(m) for m in context.moments]),
        ("notes", [_said(n) for n in context.notes]),
        ("alerted", alerted),
    ):
        if lines:
            blocks.append(_untrusted(tag, lines))
    lines = [f"[{_clock(start)}] {text}" for start, text in excerpt]
    blocks.append(_untrusted("transcript", lines))
    return "\n\n".join(blocks)


def excerpt_of(
    earlier: Sequence[TranscriptRow], chunk: TranscriptChunk | TranscriptRow, context_s: float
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


def _headline(verdict: Verdict | None, decision: str) -> str | None:
    text = " ".join(verdict.headline.split()) if verdict and decision == "yes" else ""
    if len(text) > HEADLINE_MAX_CHARS:
        text = f"{text[: HEADLINE_MAX_CHARS - 1].rstrip()}…"
    return text or None


def decide(stage: str, trigger: Trigger, verdict: Verdict | None, said: str) -> dict[str, Any]:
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
        "headline": _headline(verdict, decision),
        "new": verdict.new if verdict else None,
    }


def boundary_text(earlier: Sequence[TranscriptRow], chunk: TranscriptChunk | TranscriptRow) -> str:
    boundary = chunk.stream_time_end - BOUNDARY_WINDOW_S
    return " ".join(c.text for c in earlier if c.stream_time_end > boundary)


def sweeps(
    earlier: Sequence[TranscriptRow], chunk: TranscriptChunk | TranscriptRow, sweep_s: float
) -> bool:
    # Read from the chunk alone, so a redelivered chunk gives the same answer.
    if not sweep_s or chunk.stream_time_end // sweep_s == chunk.stream_time_start // sweep_s:
        return False
    since = chunk.stream_time_end - sweep_s
    return chunk.has_speech or any(c.stream_time_end > since for c in earlier)


def passes(
    trigger: Trigger,
    before: str,
    chunk: TranscriptChunk | TranscriptRow,
    hype: int | None,
    *,
    sweep: bool,
) -> bool:
    if sweep and (trigger.compiled.get("keywords") or trigger.compiled.get("patterns")):
        return True
    min_hype = trigger.compiled.get("min_hype")
    excited = min_hype is not None and hype is not None and hype >= min_hype
    return bool(excited) or matches_new_text(
        before,
        chunk.text,
        trigger.compiled.get("keywords", []),
        trigger.compiled.get("patterns", []),
    )


def route(d: dict[str, Any], settings: TriggersSettings) -> Literal["fire", "escalate"] | None:
    yes = d["decision"] == "yes"
    if yes and d["confidence"] >= settings.fire_confidence:
        return "fire"
    if yes or (d["decision"] == "unsure" and d["confidence"] >= settings.escalate_confidence):
        return "escalate"
    return None


def confirms(d: dict[str, Any], settings: TriggersSettings) -> bool:
    return bool(d["decision"] == "yes" and d["confidence"] >= settings.confirm_confidence)


def settle(
    d: dict[str, Any], history: History, at: float, settings: TriggersSettings
) -> Literal["fire", "escalate"] | None:
    """What one model's verdict leads to, given the trigger's alerts as they stand now.

    A confirmer's verdict escalates when an alert it didn't know about has to be asked about."""
    if history.held:
        return None
    # once a conversation has ended, its alerts no longer hold anything back
    alerted = () if history.open is False else history.alerted
    recent = is_recent(alerted, at, settings.double_check_s)
    new = d.get("new")
    if d["stage"] == "confirmer":
        if not confirms(d, settings) or (alerted and new is False):
            return None
        if history.open and new is not True:
            return None
        if recent and new is None:
            return None
        stale = unseen(alerted, d.get("seen", ()), at, settings.double_check_s)
        return "escalate" if stale else "fire"
    routed = route(d, settings)
    if routed is None or not alerted:
        return routed
    if new is False:
        return None
    return "escalate" if history.open or recent or new is None else routed


def spaced(history: History, at: float, settings: TriggersSettings) -> bool:
    return bool(history.open) or is_recent(history.alerted, at, settings.double_check_s)


@dataclass(frozen=True)
class Check:
    """A chunk at which a trigger was judged or made to wait. `order` is when that was stored."""

    at: float
    order: float
    judged: bool


def schedule(
    chunk: TranscriptChunk | TranscriptRow,
    checks: Sequence[Check],
    settings: TriggersSettings,
    *,
    passed: bool,
    recent: bool,
) -> Literal["judge", "wait"] | None:
    judged = [c for c in checks if c.judged]
    length = chunk.stream_time_end - chunk.stream_time_start
    since = chunk.stream_time_end - settings.verifier_context_s
    waiting = [
        c.at
        for c in checks
        if not c.judged
        and since - length < c.at <= chunk.stream_time_start
        # One made later by an earlier chunk, or earlier by a later one, didn't read these words.
        and not any(j.at >= c.at and j.order >= c.order for j in judged)
    ]
    # The next chunk would no longer hold the words. Half a chunk keeps rounding from deciding it.
    last_chance = bool(waiting) and min(waiting) < since + length / 2
    due = last_chance or (bool(waiting) and chunk.has_speech)
    if not (passed or due):
        return None
    gap = settings.check_gap_s
    if (
        recent
        and not last_chance
        and any(abs(j.at - chunk.stream_time_start) < gap for j in judged)
    ):
        return "wait" if passed else None
    return "judge"


def left_waiting(checks: Sequence[Check]) -> Check | None:
    """The latest check still waiting if no more chunks come. It stays that once judged itself."""
    waits = [c for c in checks if not c.judged]
    if not waits:
        return None
    last = max(waits, key=lambda c: c.at)
    if any(c.judged and c.at > last.at and c.order >= last.order for c in checks):
        return None
    return last


def _waited(trigger: Trigger) -> dict[str, Any]:
    return {"trigger_id": str(trigger.id), "stage": "deferred"}


async def ask(
    models: Models,
    stage: Literal["verifier", "confirmer"],
    stream: Stream,
    asked: dict[str, Trigger],
    excerpt: Sequence[tuple[float, str]],
    context: Context,
    *,
    stream_id: uuid.UUID | None,
) -> tuple[list[dict[str, Any]], uuid.UUID | None]:
    role, prompt, tokens = (
        (VERIFIER_ROLE, VERIFIER_PROMPT, VERIFIER_TOKENS)
        if stage == "verifier"
        else (CONFIRMER_ROLE, CONFIRMER_PROMPT, CONFIRMER_TOKENS)
    )
    result = await models.generate_structured(
        role,
        build_prompt(stream, asked, excerpt, context),
        VerifierOutput,
        system=prompt.system,
        prompt_version=prompt.ref,
        stream_id=stream_id,
        max_tokens=tokens,
    )
    verdicts = {v.id: v for v in result.value.results}
    said = _normalized(" ".join(text for _, text in excerpt))
    decisions = [
        decide(stage, t, verdicts.get(alias), said)
        | {"seen": [a.id for a in context.alerted.get(t.id, ())]}
        for alias, t in asked.items()
    ]
    return decisions, result.model_call_id


def _prefilter_pass(trigger: Trigger) -> dict[str, Any]:
    return {
        "trigger_id": str(trigger.id),
        "stage": "prefilter",
        "decision": "pass",
        "confidence": None,
        "reason": None,
        "evidence_quote": None,
    }


def _same_answer(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if (a["stage"], a["trigger_id"]) != (b["stage"], b["trigger_id"]):
        return False
    # the confirmer may be asked again once there is another alert to compare with
    return a["stage"] != "confirmer" or set(a.get("seen", ())) == set(b.get("seen", ()))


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
        self._judged_waiting: set[tuple[str, int, uuid.UUID]] = set()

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
                judged, waiting = await self._schedule(db, stream.id, triggers, passed, chunk)
                if not judged and not waiting:
                    return
                context = await self._context(db, stream.id, chunk, judged)
            await self._verify(stream, chunk, judged, waiting, earlier, context)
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
        verdicts = {uuid.UUID(d["trigger_id"]): d for d in decisions if d["stage"] == "verifier"}
        if not verdicts:
            return
        confirmed: dict[uuid.UUID, list[dict[str, Any]]] = {}
        for d in decisions:
            if d["stage"] == "confirmer":
                confirmed.setdefault(uuid.UUID(d["trigger_id"]), []).append(d)
        async with AsyncSession(self.engine) as db:
            made = {
                row.trigger_id: alert_message(stream, row)
                for row in await db.scalars(
                    select(AlertRow).where(
                        AlertRow.kind == ALERT_TRIGGER,
                        AlertRow.stream_id == stream.id,
                        AlertRow.capture_id == chunk.capture_id,
                        AlertRow.seq == chunk.seq,
                    )
                )
            }
            histories = await self._histories(db, list(verdicts), chunk)
        escalated: list[uuid.UUID] = []
        raced: list[uuid.UUID] = []
        overtaken: list[uuid.UUID] = []
        for trigger_id, d in verdicts.items():
            if trigger_id in made:
                await publish_alert(self.redis, self.bus, made[trigger_id])
                continue
            routed = settle(d, histories[trigger_id], chunk.stream_time_start, self.settings)
            if routed == "fire":
                if not await self._fire(stream, chunk, d):
                    raced.append(trigger_id)
            elif routed == "escalate":
                answers = confirmed.get(trigger_id, [])
                if not answers:
                    escalated.append(trigger_id)
                elif await self._fire_confirmed(stream, chunk, answers[-1]) and len(answers) == 1:
                    overtaken.append(trigger_id)
        if raced:
            # Another worker alerted while this chunk was judged, so ask again knowing that alert.
            async with AsyncSession(self.engine) as db:
                histories = await self._histories(db, raced, chunk)
            at = chunk.stream_time_start
            escalated += [
                i
                for i in raced
                if settle(verdicts[i], histories[i], at, self.settings) == "escalate"
            ]
        if escalated:
            overtaken += await self._confirm(stream, chunk, escalated)
        if overtaken:
            log.info("cascade.confirming_again", triggers=[str(i) for i in overtaken])
            await self._confirm(stream, chunk, overtaken)

    async def _histories(
        self, db: AsyncSession, triggers: Sequence[uuid.UUID], chunk: TranscriptChunk
    ) -> dict[uuid.UUID, History]:
        at = chunk.stream_time_start
        histories = await load_histories(db, triggers, at, self.settings)
        if not any(h.open is False and h.alerted for h in histories.values()):
            return histories
        # After a restart, earlier speech can still be waiting to be redelivered.
        pending = await pending_messages(self.redis, PERCEPTION_TRANSCRIPT, GROUP, TranscriptChunk)
        unjudged = [
            c.stream_time_start
            for c in pending
            if c.stream_id == chunk.stream_id and c.has_speech and c.stream_time_start < at
        ]
        if not unjudged:
            return histories
        return await load_histories(db, triggers, at, self.settings, unjudged=unjudged)

    async def _checks(
        self, db: AsyncSession, stream: uuid.UUID, capture_id: str, first: int, last: int
    ) -> dict[str, list[Check]]:
        rows = await db.execute(
            select(
                TriggerEvaluation.stream_time_start,
                TriggerEvaluation.created_at,
                TriggerEvaluation.decisions,
            ).where(
                TriggerEvaluation.stream_id == stream,
                TriggerEvaluation.capture_id == capture_id,
                TriggerEvaluation.seq.between(first, last),
            )
        )
        checks: dict[str, list[Check]] = {}
        for at, created_at, decisions in rows:
            for d in decisions:
                if d["stage"] in ("verifier", "deferred"):
                    check = Check(at, created_at.timestamp(), d["stage"] == "verifier")
                    checks.setdefault(d["trigger_id"], []).append(check)
        return checks

    async def _schedule(
        self,
        db: AsyncSession,
        stream: uuid.UUID,
        triggers: Sequence[Trigger],
        passed: Sequence[Trigger],
        chunk: TranscriptChunk,
    ) -> tuple[list[Trigger], list[Trigger]]:
        first, last = chunk.seq - NEARBY_CHUNKS, chunk.seq + NEARBY_CHUNKS
        checks = await self._checks(db, stream, chunk.capture_id, first, last)
        repeating = [t.id for t in triggers if t.kind == TRIGGER_REPEATING]
        histories = await self._histories(db, repeating, chunk)
        judged, waiting = [], []
        for t in triggers:
            step = schedule(
                chunk,
                checks.get(str(t.id), []),
                self.settings,
                passed=t in passed,
                recent=spaced(
                    histories.get(t.id, History()), chunk.stream_time_start, self.settings
                ),
            )
            if step == "judge":
                judged.append(t)
            elif step == "wait":
                waiting.append(t)
        return judged, waiting

    async def _context(
        self,
        db: AsyncSession,
        stream: uuid.UUID,
        chunk: TranscriptChunk,
        triggers: Sequence[Trigger],
    ) -> Context:
        before = chunk.stream_time_end - self.settings.context_guard_s
        reported = await load_reported(db, stream, chunk.capture_id, before)
        histories = await self._histories(db, [t.id for t in triggers], chunk)
        return replace(reported, alerted={i: h.alerted for i, h in histories.items()})

    async def _confirm(
        self, stream: Stream, chunk: TranscriptChunk, escalated: list[uuid.UUID]
    ) -> list[uuid.UUID]:
        """Returns the triggers that alerted elsewhere while the confirmer was deciding."""
        context_s = self.settings.confirmer_context_s
        async with AsyncSession(self.engine) as db:
            triggers = list(
                await db.scalars(
                    select(Trigger)
                    .where(Trigger.id.in_(escalated), Trigger.status == TRIGGER_ACTIVE)
                    .order_by(Trigger.created_at, Trigger.id)
                )
            )
            excerpt = excerpt_of(await _earlier(db, stream.id, chunk, context_s), chunk, context_s)
            context = await self._context(db, stream.id, chunk, triggers)
        # Every call runs to its own end, so one failure doesn't discard the others' answers.
        outcomes = await asyncio.gather(
            *(self._confirm_one(stream, chunk, t, excerpt, context) for t in triggers),
            return_exceptions=True,
        )
        overtaken = []
        for trigger, outcome in zip(triggers, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome:
                overtaken.append(trigger.id)
        return overtaken

    async def _confirm_one(
        self,
        stream: Stream,
        chunk: TranscriptChunk,
        trigger: Trigger,
        excerpt: Sequence[tuple[float, str]],
        context: Context,
    ) -> bool:
        async with self._confirms:
            [decision], call_id = await ask(
                self.models,
                "confirmer",
                stream,
                {"t1": trigger},
                excerpt,
                context,
                stream_id=stream.id,
            )
        stored = await self._append(stream, chunk, [decision], [call_id] if call_id else [])
        answer = next(d for d in stored if _same_answer(d, decision))
        return await self._fire_confirmed(stream, chunk, answer)

    async def _append(
        self,
        stream: Stream,
        chunk: TranscriptChunk,
        decisions: list[dict[str, Any]],
        call_ids: list[uuid.UUID],
    ) -> list[dict[str, Any]]:
        """Adds answers to a chunk's stored ones, keeping the first of any given twice."""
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
            stored = row.decisions
            new = [d for d in decisions if not any(_same_answer(d, s) for s in stored)]
            if new:
                row.decisions = [*stored, *new]
                row.model_call_ids = [*row.model_call_ids, *call_ids]
            return [*stored, *new]

    async def _fire_confirmed(
        self, stream: Stream, chunk: TranscriptChunk, d: dict[str, Any]
    ) -> bool:
        """True if another alert came first, so the confirmer has to be asked about that one."""
        if await self._settled(chunk, d) == "fire" and await self._fire(stream, chunk, d):
            return False
        return await self._settled(chunk, d) == "escalate"

    async def _settled(
        self, chunk: TranscriptChunk, d: dict[str, Any]
    ) -> Literal["fire", "escalate"] | None:
        trigger_id = uuid.UUID(d["trigger_id"])
        async with AsyncSession(self.engine) as db:
            histories = await self._histories(db, [trigger_id], chunk)
        return settle(d, histories[trigger_id], chunk.stream_time_start, self.settings)

    async def _fire(self, stream: Stream, chunk: TranscriptChunk, d: dict[str, Any]) -> bool:
        alert = await fire(
            self.engine,
            stream,
            chunk,
            uuid.UUID(d["trigger_id"]),
            settings=self.settings,
            stage=d["stage"],
            confidence=d["confidence"],
            headline=d.get("headline"),
            quote=d["evidence_quote"],
            seen=d.get("seen", ()),
        )
        if alert is None:
            return False
        await publish_alert(self.redis, self.bus, alert)
        return True

    async def _prefilter(
        self,
        db: AsyncSession,
        stream: uuid.UUID,
        triggers: Sequence[Trigger],
        earlier: Sequence[TranscriptRow],
        chunk: TranscriptChunk,
    ) -> list[Trigger]:
        before = boundary_text(earlier, chunk)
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
        sweep = sweeps(earlier, chunk, self.settings.sweep_s)
        return [t for t in triggers if passes(t, before, chunk, hype, sweep=sweep)]

    async def _ask_verifier(
        self,
        stream: Stream,
        chunk: TranscriptChunk,
        judged: Sequence[Trigger],
        earlier: Sequence[TranscriptRow],
        context: Context,
    ) -> tuple[list[dict[str, Any]], list[uuid.UUID]]:
        excerpt = excerpt_of(earlier, chunk, self.settings.verifier_context_s)
        decisions = [_prefilter_pass(t) for t in judged]
        call_ids: list[uuid.UUID] = []
        for batch in batched(judged, self.settings.max_per_call):
            asked = {f"t{i}": trigger for i, trigger in enumerate(batch, 1)}
            verdicts, call_id = await ask(
                self.models, "verifier", stream, asked, excerpt, context, stream_id=stream.id
            )
            if call_id is not None:
                call_ids.append(call_id)
            decisions += verdicts
        return decisions, call_ids

    async def _verify(
        self,
        stream: Stream,
        chunk: TranscriptChunk,
        judged: Sequence[Trigger],
        waiting: Sequence[Trigger],
        earlier: Sequence[TranscriptRow],
        context: Context,
    ) -> None:
        decisions, call_ids = await self._ask_verifier(stream, chunk, judged, earlier, context)
        decisions += [_waited(t) for t in waiting]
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
        log.info("cascade.evaluated", judged=len(judged), waiting=len(waiting), calls=len(call_ids))

    async def close_captures(self) -> Counter[str]:
        """Judges the matches left waiting where a capture ended.

        Returns how much there still is to check, by stream."""
        unhandled = await unhandled_messages(
            self.redis, PERCEPTION_TRANSCRIPT, GROUP, TranscriptChunk
        )
        unchecked = Counter(c.stream_id for c in unhandled)
        busy = {c.capture_id for c in unhandled}
        quiet_since = func.now() - timedelta(seconds=self.settings.expiry_grace_s)
        rows = exists().where(
            TranscriptRow.stream_id == CaptureSession.stream_id,
            TranscriptRow.capture_id == CaptureSession.id,
        )
        all_in = or_(
            rows.where(TranscriptRow.seq == CaptureSession.last_seq),
            and_(
                CaptureSession.ended_at <= quiet_since,
                ~rows.where(TranscriptRow.created_at > quiet_since),
            ),
        )
        async with AsyncSession(self.engine) as db:
            ended = (
                await db.execute(
                    select(Stream, CaptureSession.id, all_in)
                    .join(Stream, Stream.id == CaptureSession.stream_id)
                    .where(
                        CaptureSession.ended_at
                        > func.now() - timedelta(seconds=self.settings.expiry_max_s),
                        exists().where(
                            Trigger.stream_id == Stream.id, Trigger.status == TRIGGER_ACTIVE
                        ),
                    )
                )
            ).all()
        captures = {capture_id for _, capture_id, _ in ended}
        self._judged_waiting = {j for j in self._judged_waiting if j[0] in captures}
        for stream, capture_id, complete in ended:
            if capture_id in busy:
                continue
            if not complete:
                unchecked[stream.stream_id] += 1
                continue
            try:
                await self._close(stream, capture_id)
            except Exception:
                log.exception("cascade.close_failed", capture_id=capture_id)
                unchecked[stream.stream_id] += 1
        return unchecked

    async def _close(self, stream: Stream, capture_id: str) -> None:
        async with AsyncSession(self.engine) as db:
            last = await db.scalar(
                select(func.max(TriggerEvaluation.seq)).where(
                    TriggerEvaluation.stream_id == stream.id,
                    TriggerEvaluation.capture_id == capture_id,
                )
            )
            if last is None:
                return
            checks = await self._checks(db, stream.id, capture_id, last - NEARBY_CHUNKS, last)
            waiting: dict[float, list[Trigger]] = {}
            for trigger in await db.scalars(
                select(Trigger)
                .where(Trigger.stream_id == stream.id, Trigger.status == TRIGGER_ACTIVE)
                .order_by(Trigger.created_at, Trigger.id)
            ):
                if check := left_waiting(checks.get(str(trigger.id), [])):
                    waiting.setdefault(check.at, []).append(trigger)
            rows = await db.scalars(
                select(TranscriptRow)
                .where(
                    TranscriptRow.stream_id == stream.id,
                    TranscriptRow.capture_id == capture_id,
                    TranscriptRow.stream_time_start.in_(list(waiting)),
                )
                .order_by(TranscriptRow.seq)
            )
            chunks = [
                TranscriptChunk(
                    stream_id=stream.stream_id,
                    capture_id=capture_id,
                    seq=row.seq,
                    stream_time_start=row.stream_time_start,
                    stream_time_end=row.stream_time_end,
                    text=row.text,
                    has_speech=row.has_speech,
                    created_at=row.created_at,
                )
                for row in rows
            ]
        for chunk in chunks:
            keys = {t: (capture_id, chunk.seq, t.id) for t in waiting[chunk.stream_time_start]}
            triggers = [t for t, key in keys.items() if key not in self._judged_waiting]
            if triggers:
                await self._judge_waiting(stream, chunk, triggers)
                self._judged_waiting |= set(keys.values())

    async def _judge_waiting(
        self, stream: Stream, chunk: TranscriptChunk, triggers: Sequence[Trigger]
    ) -> None:
        with structlog.contextvars.bound_contextvars(capture_id=chunk.capture_id, seq=chunk.seq):
            async with AsyncSession(self.engine) as db:
                stored = await self._decisions(db, stream.id, chunk) or []
                # judged before a crash, so only what follows from it may be missing
                judged = {d["trigger_id"] for d in stored if d["stage"] == "verifier"}
                asked = [t for t in triggers if str(t.id) not in judged]
                context_s = self.settings.verifier_context_s
                earlier = await _earlier(db, stream.id, chunk, context_s)
                context = await self._context(db, stream.id, chunk, asked)
            if asked:
                decisions, call_ids = await self._ask_verifier(
                    stream, chunk, asked, earlier, context
                )
                stored = await self._append(stream, chunk, decisions, call_ids)
                log.info("cascade.judged_waiting", judged=len(asked), calls=len(call_ids))
            own = {str(t.id) for t in triggers}
            await self._act(stream, chunk, [d for d in stored if d["trigger_id"] in own])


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
