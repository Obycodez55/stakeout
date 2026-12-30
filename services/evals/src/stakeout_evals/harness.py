"""Offline re-runs of one stored run's transcript. They read its rows and change nothing."""

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from itertools import batched
from pathlib import Path
from statistics import median
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_evals.labels import Labels, TriggerLabel
from stakeout_evals.report import TriggerRecord, read_report
from stakeout_evals.scoring import HypePoint as ScoredPoint
from stakeout_evals.scoring import TriggerScore, score_hype, score_triggers
from stakeout_shared.compiler import COMPILER_VERSION, compile_trigger, validate_compiled
from stakeout_shared.db import (
    TRIGGER_ACTIVE,
    TRIGGER_REPEATING,
    HypePoint,
    ModelCall,
    Stream,
    TranscriptChunk,
    Trigger,
    TriggerEvaluation,
)
from stakeout_shared.models import Models
from stakeout_shared.settings import HypeSettings, TriggersSettings
from stakeout_triggers.alerts import mark_fired
from stakeout_triggers.cascade import (
    BOUNDARY_WINDOW_S,
    Check,
    ask,
    boundary_text,
    excerpt_of,
    left_waiting,
    passes,
    schedule,
    settle,
    spaced,
    sweeps,
)
from stakeout_triggers.context import (
    Alerted,
    Context,
    History,
    history_of,
    load_reported,
    present_spans,
    shows_subject,
)
from stakeout_triggers.flood import limit
from stakeout_understanding.hype import score_from_z

DEFAULT_REPEATS = 3


@dataclass(frozen=True)
class Run:
    stream: Stream
    duration_s: float
    chunks: list[TranscriptChunk]
    hype: list[HypePoint]


async def load_run(engine: AsyncEngine, stream_id: str, duration_s: float) -> Run:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        stream = await db.scalar(select(Stream).where(Stream.stream_id == stream_id))
        if stream is None:
            raise ValueError(f"there is no stored run {stream_id!r}")
        chunks = await db.scalars(
            select(TranscriptChunk)
            .where(TranscriptChunk.stream_id == stream.id)
            .order_by(TranscriptChunk.capture_id, TranscriptChunk.seq)
        )
        hype = await db.scalars(
            select(HypePoint)
            .where(HypePoint.stream_id == stream.id)
            .order_by(HypePoint.window_start)
        )
        return Run(stream, duration_s, list(chunks), list(hype))


def load_compiled(path: Path) -> list[TriggerRecord]:
    return [TriggerRecord.model_validate(t) for t in read_report(path)["collected"]["triggers"]]


def save_compiled(path: Path, records: Sequence[TriggerRecord]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    collected = {"triggers": [r.model_dump(mode="json") for r in records]}
    path.write_text(json.dumps({"collected": collected}, indent=2) + "\n", encoding="utf-8")


async def compile_labels(
    models: Models, labels: Sequence[TriggerLabel], title: str | None
) -> list[TriggerRecord]:
    records = []
    for label in labels:
        compiled = await compile_trigger(models, label.text, title=title)
        ok = compiled.status == "ok"
        records.append(
            TriggerRecord(
                label_id=label.id,
                text=label.text,
                compiled=compiled.model_dump() if ok else None,
                compiler_version=COMPILER_VERSION,
                error=None if ok else compiled.reason,
            )
        )
    return records


def _triggers(records: Sequence[TriggerRecord]) -> dict[str, Trigger]:
    triggers = {}
    for record in records:
        if record.compiled is None:
            continue
        compiled = validate_compiled(record.compiled)
        triggers[record.label_id] = Trigger(
            id=uuid.uuid4(),
            text=record.text,
            compiled=compiled.model_dump(),
            kind=compiled.kind,
            status=TRIGGER_ACTIVE,
            last_fired_stream_time=None,
        )
    return triggers


def _earlier(run: Run, index: int, context_s: float) -> list[TranscriptChunk]:
    chunk = run.chunks[index]
    earlier: list[TranscriptChunk] = []
    for row in reversed(run.chunks[:index]):
        if row.capture_id != chunk.capture_id:
            break
        if row.stream_time_end <= chunk.stream_time_end - context_s:
            break
        if row.has_speech:
            earlier.append(row)
    return earlier[::-1]


def _hype_score(run: Run, chunk: TranscriptChunk, max_age_s: float) -> int | None:
    for point in reversed(run.hype):
        if (
            point.window_start < chunk.stream_time_end
            and point.window_end >= chunk.stream_time_start - max_age_s
        ):
            return point.score
    return None


def _passing(
    run: Run, index: int, triggers: Mapping[str, Trigger], settings: TriggersSettings
) -> list[str]:
    chunk = run.chunks[index]
    earlier = _earlier(run, index, max(settings.verifier_context_s, BOUNDARY_WINDOW_S))
    before = boundary_text(earlier, chunk)
    hype = _hype_score(run, chunk, settings.min_hype_max_age_s)
    sweep = sweeps(earlier, chunk, settings.sweep_s)
    return [
        label_id
        for label_id, trigger in triggers.items()
        if trigger.status == TRIGGER_ACTIVE and passes(trigger, before, chunk, hype, sweep=sweep)
    ]


def prefilter(
    run: Run,
    labels: Sequence[TriggerLabel],
    records: Sequence[TriggerRecord],
    settings: TriggersSettings,
) -> dict[str, Any]:
    triggers = _triggers(records)
    passed: dict[str, list[int]] = {label_id: [] for label_id in triggers}
    for index in range(len(run.chunks)):
        for label_id in _passing(run, index, triggers, settings):
            passed[label_id].append(index)
    results = {}
    for label in labels:
        if label.id not in triggers:
            continue
        indexes = passed.get(label.id, [])
        first = []
        for occurrence in label.occurrences:
            found = next(
                (
                    run.chunks[i]
                    for i in indexes
                    if run.chunks[i].stream_time_end > occurrence.at - occurrence.early_s
                ),
                None,
            )
            late = None if found is None else found.stream_time_start - occurrence.at
            first.append({"at": occurrence.at, "first_pass_s": late})
        results[label.id] = {"passes": len(indexes), "occurrences": first}
    total = sum(len(indexes) for indexes in passed.values())
    asked = len(run.chunks) * len(triggers)
    return {
        "chunks": len(run.chunks),
        "passes": total,
        "pass_rate": total / asked if asked else None,
        "triggers": results,
        "skipped": [label.id for label in labels if label.id not in triggers],
    }


def verifier_calls(run: Run, records: Sequence[TriggerRecord], settings: TriggersSettings) -> int:
    # nothing fires here, so no one-shot or spacing takes a check out: an upper bound
    triggers = _triggers(records)
    return sum(
        len(list(batched(_passing(run, i, triggers, settings), settings.max_per_call)))
        for i in range(len(run.chunks))
    )


def _holds_occurrence(label: TriggerLabel, chunk: TranscriptChunk, context_s: float) -> bool:
    since = chunk.stream_time_end - context_s
    return any(since <= o.at < chunk.stream_time_end for o in label.occurrences)


Reported = Callable[[TranscriptChunk], Awaitable[Context]]


class Replay:
    """The alert engine's memory for one walk: what was checked, what alerted, and the limits."""

    def __init__(
        self, run: Run, triggers: Mapping[str, Trigger], settings: TriggersSettings
    ) -> None:
        self.run = run
        self.triggers = triggers
        self.settings = settings
        self.alerts: dict[str, list[float]] = {label_id: [] for label_id in triggers}
        self.quiet: dict[str, list[float]] = {label_id: [] for label_id in triggers}
        self.said: dict[str, list[Alerted]] = {label_id: [] for label_id in triggers}
        self.said_yes: dict[str, list[float]] = {label_id: [] for label_id in triggers}
        self.checks: dict[tuple[str, str], list[Check]] = {}
        self.sent: list[tuple[uuid.UUID, float, bool]] = []

    def steps(self) -> Iterator[tuple[int, list[str]]]:
        """Each chunk with the triggers to judge there, and where a capture ends, those left."""
        last = {chunk.capture_id: index for index, chunk in enumerate(self.run.chunks)}
        for index, chunk in enumerate(self.run.chunks):
            yield index, self.judged(index)
            if index == last[chunk.capture_id]:
                yield from self._left(chunk.capture_id)

    def _left(self, capture_id: str) -> Iterator[tuple[int, list[str]]]:
        left: dict[int, list[str]] = {}
        for label_id, trigger in self.triggers.items():
            check = left_waiting(self.checks.get((label_id, capture_id), []))
            if check and trigger.status == TRIGGER_ACTIVE:
                left.setdefault(int(check.order), []).append(label_id)
        yield from sorted(left.items())

    def judged(self, index: int) -> list[str]:
        chunk = self.run.chunks[index]
        passed = _passing(self.run, index, self.triggers, self.settings)
        judged = []
        for label_id, trigger in self.triggers.items():
            if trigger.status != TRIGGER_ACTIVE:
                continue
            checks = self.checks.setdefault((label_id, chunk.capture_id), [])
            recent = trigger.kind == TRIGGER_REPEATING and spaced(
                self.history(label_id, chunk), chunk.stream_time_start, self.settings
            )
            step = schedule(chunk, checks, self.settings, passed=label_id in passed, recent=recent)
            if step is None:
                continue
            checks.append(Check(chunk.stream_time_start, index, step == "judge"))
            if step == "judge":
                judged.append(label_id)
        return judged

    def heard(self, label_id: str, chunk: TranscriptChunk, verdict: Mapping[str, Any]) -> None:
        if shows_subject(verdict, self.settings):
            self.said_yes[label_id].append(chunk.stream_time_start)

    def history(self, label_id: str, chunk: TranscriptChunk) -> History:
        compiled, at = self.triggers[label_id].compiled, chunk.stream_time_start
        present = present_spans(
            compiled,
            self.said_yes[label_id],
            ((p.window_start, p.window_end, p.score) for p in self.run.hype),
        )
        mention = compiled.get("mode") == "mention"
        return history_of(self.said[label_id], present, at, self.settings, mention=mention)

    def fire(self, label_id: str, chunk: TranscriptChunk, d: Mapping[str, Any]) -> None:
        trigger, at = self.triggers[label_id], chunk.stream_time_start
        if trigger.status != TRIGGER_ACTIVE:
            return
        limited = limit(self.sent, trigger, at, self.settings)
        if limited == "drop":
            return
        mark_fired(trigger, at)
        self.sent.append((trigger.id, at, limited == "quiet"))
        self.alerts[label_id].append(at)
        if limited == "quiet":
            self.quiet[label_id].append(at)
        quote = d.get("evidence_quote") or ""
        headline = d.get("headline") or ""
        self.said[label_id].append(Alerted(str(len(self.sent)), at, headline, quote))


@dataclass
class Walk:
    alerts: dict[str, list[float]]
    quiet: dict[str, list[float]]
    decisions: list[dict[str, Any]]
    call_ids: list[uuid.UUID]
    refused_first: int = 0
    refused_after_alert: int = 0


async def walk(
    run: Run,
    labels: Sequence[TriggerLabel],
    records: Sequence[TriggerRecord],
    models: Models,
    settings: TriggersSettings,
    reported: Reported,
) -> Walk:
    triggers = _triggers(records)
    label_of = {trigger.id: label_id for label_id, trigger in triggers.items()}
    by_id = {label.id: label for label in labels}
    replay = Replay(run, triggers, settings)
    result = Walk(replay.alerts, replay.quiet, [], [])

    for index, judged in replay.steps():
        if not judged:
            continue
        chunk = run.chunks[index]
        excerpt = excerpt_of(
            _earlier(run, index, settings.verifier_context_s),
            chunk,
            settings.verifier_context_s,
        )
        context = replace(
            await reported(chunk),
            alerted={triggers[i].id: replay.history(i, chunk).alerted for i in judged},
        )
        verdicts: list[dict[str, Any]] = []
        for batch in batched(judged, settings.max_per_call):
            asked = {f"t{i}": triggers[label_id] for i, label_id in enumerate(batch, 1)}
            decisions, call_id = await ask(
                models, "verifier", run.stream, asked, excerpt, context, stream_id=None
            )
            verdicts += decisions
            if call_id is not None:
                result.call_ids.append(call_id)
        alerted_before = {label_id for label_id, at in result.alerts.items() if at}
        for d in verdicts:
            label_id = label_of[uuid.UUID(d["trigger_id"])]
            replay.heard(label_id, chunk, d)
            at = chunk.stream_time_start
            routed = settle(d, replay.history(label_id, chunk), at, settings)
            accepted = routed == "fire"
            entry = {"seq": chunk.seq, "at": at, "trigger": label_id, **d}
            result.decisions.append(entry)
            if routed == "escalate" and triggers[label_id].status == TRIGGER_ACTIVE:
                context_s = settings.confirmer_context_s
                longer = excerpt_of(_earlier(run, index, context_s), chunk, context_s)
                [confirmed], call_id = await ask(
                    models,
                    "confirmer",
                    run.stream,
                    {"t1": triggers[label_id]},
                    longer,
                    context,
                    stream_id=None,
                )
                if call_id is not None:
                    result.call_ids.append(call_id)
                result.decisions.append({**entry, **confirmed})
                replay.heard(label_id, chunk, confirmed)
                history = replay.history(label_id, chunk)
                accepted = settle(confirmed, history, at, settings) == "fire"
                if accepted:
                    replay.fire(label_id, chunk, confirmed)
            elif accepted:
                replay.fire(label_id, chunk, d)
            holds = _holds_occurrence(by_id[label_id], chunk, settings.verifier_context_s)
            if holds and not accepted:
                if label_id in alerted_before:
                    result.refused_after_alert += 1
                else:
                    result.refused_first += 1
    return result


async def call_cost(engine: AsyncEngine, call_ids: Sequence[uuid.UUID]) -> Decimal:
    async with engine.connect() as conn:
        total = await conn.scalar(
            select(func.coalesce(func.sum(ModelCall.cost_usd), 0)).where(ModelCall.id.in_(call_ids))
        )
    return Decimal(total or 0)


async def rejudge(
    run: Run,
    labels: Labels,
    records: Sequence[TriggerRecord],
    models: Models,
    settings: TriggersSettings,
    engine: AsyncEngine,
    *,
    repeats: int = DEFAULT_REPEATS,
) -> dict[str, Any]:
    async def reported(chunk: TranscriptChunk) -> Context:
        before = chunk.stream_time_end - settings.context_guard_s
        async with AsyncSession(engine) as db:
            return await load_reported(db, run.stream.id, chunk.capture_id, before)

    # a label added since the forms were compiled would count as a miss it never had a chance at
    compiled = {r.label_id for r in records}
    scored = [label for label in labels.triggers if label.id in compiled]
    walks = await asyncio.gather(
        *(walk(run, scored, records, models, settings, reported) for _ in range(repeats))
    )
    scores: list[TriggerScore] = [
        score_triggers(scored, w.alerts, duration_s=run.duration_s) for w in walks
    ]
    found = {
        label.id: {
            str(o.at): sum(
                any(hit.at == o.at for r in s.triggers if r.id == label.id for hit in r.hits)
                for s in scores
            )
            for o in label.occurrences
        }
        for label in scored
    }
    return {
        "repeats": [
            {
                "score": asdict(score),
                "calls": len(w.call_ids),
                "quiet": w.quiet,
                "cost_usd": str(await call_cost(engine, w.call_ids)),
                "refused_before_any_alert": w.refused_first,
                "refused_after_an_alert": w.refused_after_alert,
                "decisions": w.decisions,
            }
            for w, score in zip(walks, scores, strict=True)
        ],
        "median_precision": _median([s.precision for s in scores]),
        "median_recall": _median([s.recall for s in scores]),
        "found": found,
        "skipped": [label.id for label in labels.triggers if label.id not in compiled],
    }


def _median(values: Sequence[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return median(known) if known else None


Decisions = Mapping[tuple[str, int, uuid.UUID, str], dict[str, Any]]


async def load_decisions(
    engine: AsyncEngine, stream: uuid.UUID, labels: Sequence[TriggerLabel]
) -> tuple[dict[str, Trigger], Decisions]:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        stored = await db.scalars(
            select(Trigger).where(Trigger.stream_id == stream).order_by(Trigger.created_at)
        )
        by_text = {trigger.text: trigger for trigger in stored}
        rows = await db.scalars(
            select(TriggerEvaluation).where(TriggerEvaluation.stream_id == stream)
        )
        decisions = {
            (row.capture_id, row.seq, uuid.UUID(d["trigger_id"]), d["stage"]): d
            for row in rows
            for d in row.decisions
        }
    triggers = {label.id: by_text[label.text] for label in labels if label.text in by_text}
    if not triggers:
        raise ValueError("the stored run has no triggers with these labels' text")
    return triggers, decisions


def _stored(
    decisions: Decisions,
    key: tuple[str, int, uuid.UUID],
    stage: str,
    alerted: Sequence[Alerted],
) -> dict[str, Any] | None:
    found = decisions.get((*key, stage))
    if found is None:
        return None
    # the alerts it saw have other ids than this walk's
    return {**found, "stage": stage, "seen": [a.id for a in alerted]}


def reroute(
    run: Run,
    labels: Sequence[TriggerLabel],
    stored: Mapping[str, Trigger],
    decisions: Decisions,
    settings: TriggersSettings,
) -> dict[str, Any]:
    triggers = {
        label_id: Trigger(
            id=t.id,
            compiled=t.compiled,
            kind=t.kind,
            status=TRIGGER_ACTIVE,
            last_fired_stream_time=None,
        )
        for label_id, t in stored.items()
    }
    replay = Replay(run, triggers, settings)
    unknown: dict[str, list[float]] = {label_id: [] for label_id in triggers}
    for index, judged in replay.steps():
        chunk = run.chunks[index]
        for label_id in judged:
            trigger = triggers[label_id]
            key = (chunk.capture_id, chunk.seq, trigger.id)
            at = chunk.stream_time_start
            history = replay.history(label_id, chunk)
            verdict = _stored(decisions, key, "verifier", history.alerted)
            if verdict is not None:
                replay.heard(label_id, chunk, verdict)
            routed = None if verdict is None else settle(verdict, history, at, settings)
            if routed == "escalate":
                verdict = _stored(decisions, key, "confirmer", history.alerted)
                if verdict is not None:
                    replay.heard(label_id, chunk, verdict)
                routed = None if verdict is None else settle(verdict, history, at, settings)
            if verdict is None:
                unknown[label_id].append(at)
            elif routed == "fire":
                replay.fire(label_id, chunk, verdict)
    scored = [label for label in labels if label.id in triggers]
    return {
        "score": asdict(score_triggers(scored, replay.alerts, duration_s=run.duration_s)),
        "alerts": replay.alerts,
        "unknown": unknown,
    }


def rehype(run: Run, labels: Labels, hype: HypeSettings) -> dict[str, Any]:
    weights = hype.weights.model_dump()
    points = []
    for row in run.hype:
        z = {name: parts["z"] for name, parts in row.components.items()}
        point = score_from_z(z, weights, hype.sigmoid_center, hype.sigmoid_scale)
        if point is not None:
            points.append(ScoredPoint(row.window_start, row.window_end, point.score))
    return asdict(score_hype(labels, points))
