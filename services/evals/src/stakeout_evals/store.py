import uuid
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_evals.labels import TriggerLabel
from stakeout_evals.report import EvaluationCounts, FeedbackCount, ModelUsage, TriggerRecord
from stakeout_shared.compiler import validate_compiled
from stakeout_shared.db import (
    OUTCOME_ERROR,
    TRIGGER_ACTIVE,
    Alert,
    CaptureSession,
    Feedback,
    Follow,
    FuserRun,
    ModelCall,
    Moment,
    Stream,
    TranscriptChunk,
    Trigger,
    TriggerEvaluation,
)


async def stream_pk(engine: AsyncEngine, stream_id: str) -> uuid.UUID | None:
    async with engine.connect() as conn:
        return await conn.scalar(select(Stream.id).where(Stream.stream_id == stream_id))


async def final_fuser_run_exists(
    engine: AsyncEngine, pk: uuid.UUID, capture_id: str, last_seq: int
) -> bool:
    async with engine.connect() as conn:
        found = await conn.scalar(
            select(FuserRun.id).where(
                FuserRun.stream_id == pk,
                FuserRun.capture_id == capture_id,
                FuserRun.window_last_seq == last_seq,
            )
        )
    return found is not None


async def model_usage(engine: AsyncEngine, pk: uuid.UUID | None = None) -> list[ModelUsage]:
    query = (
        select(
            ModelCall.role,
            ModelCall.provider,
            ModelCall.model,
            func.count().label("calls"),
            func.count(case((ModelCall.outcome == OUTCOME_ERROR, 1))).label("errors"),
            func.coalesce(func.sum(ModelCall.cost_usd), 0).label("cost"),
            func.count(case((ModelCall.cost_usd.is_(None), 1))).label("unpriced"),
            func.coalesce(func.sum(ModelCall.input_tokens), 0).label("tokens_in"),
            func.coalesce(func.sum(ModelCall.output_tokens), 0).label("tokens_out"),
        )
        .group_by(ModelCall.role, ModelCall.provider, ModelCall.model)
        .order_by(ModelCall.role, ModelCall.provider, ModelCall.model)
    )
    if pk is not None:
        query = query.where(ModelCall.stream_id == pk)
    async with engine.connect() as conn:
        rows = (await conn.execute(query)).all()
    return [
        ModelUsage(
            role=row.role,
            provider=row.provider,
            model=row.model,
            calls=row.calls,
            errors=row.errors,
            cost_usd=str(Decimal(row.cost)),
            unpriced_calls=row.unpriced,
            input_tokens=int(row.tokens_in),
            output_tokens=int(row.tokens_out),
        )
        for row in rows
    ]


async def chunk_to_moment_latency(engine: AsyncEngine, pk: uuid.UUID) -> list[float]:
    async with engine.connect() as conn:
        chunks = {
            (row.capture_id, row.seq): row.created_at
            for row in await conn.execute(
                select(
                    TranscriptChunk.capture_id, TranscriptChunk.seq, TranscriptChunk.created_at
                ).where(TranscriptChunk.stream_id == pk)
            )
        }
        moments = (
            await conn.execute(
                select(Moment.created_at, Moment.evidence).where(Moment.stream_id == pk)
            )
        ).all()
    latencies: list[float] = []
    for created_at, evidence in moments:
        cited = [
            chunks[key]
            for item in evidence
            if (key := (item.get("capture_id"), item.get("seq"))) in chunks
        ]
        if cited:
            latencies.append((created_at - max(cited)).total_seconds())
    return latencies


# A replay's address isn't a platform one, so it can't be followed through the API.
async def ensure_follow(engine: AsyncEngine, user_id: uuid.UUID, pk: uuid.UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            insert(Follow)
            .values(user_id=user_id, stream_id=pk, auto_alerts=True, hype_alerts=True)
            .on_conflict_do_nothing(index_elements=[Follow.user_id, Follow.stream_id])
        )


def match_pinned(
    labels: Sequence[TriggerLabel], pinned: Sequence[TriggerRecord]
) -> list[TriggerRecord]:
    earlier = {(r.label_id, r.text): r for r in pinned}
    matched = []
    for label in labels:
        record = earlier.get((label.id, label.text))
        if record is None or (record.compiled is None and record.error is None):
            raise ValueError(f"the pinned report has no compiled form for trigger {label.id!r}")
        matched.append(record)
    return matched


async def pin_triggers(
    engine: AsyncEngine, user_id: uuid.UUID, pk: uuid.UUID, records: Sequence[TriggerRecord]
) -> list[TriggerRecord]:
    pinned = []
    async with engine.begin() as conn:
        for record in records:
            if record.compiled is None:
                pinned.append(record.model_copy(update={"trigger_id": None}))
                continue
            compiled = validate_compiled(record.compiled)
            trigger_id = await conn.scalar(
                insert(Trigger)
                .values(
                    user_id=user_id,
                    stream_id=pk,
                    text=record.text,
                    compiled=compiled.model_dump(),
                    compiler_version=record.compiler_version or "pinned",
                    kind=compiled.kind,
                    cooldown_s=compiled.cooldown_s,
                    status=TRIGGER_ACTIVE,
                )
                .returning(Trigger.id)
            )
            pinned.append(record.model_copy(update={"trigger_id": str(trigger_id)}))
    return pinned


# Nobody votes on a run's own alerts while it plays, so this counts every vote stored.
async def feedback_counts(engine: AsyncEngine) -> list[FeedbackCount]:
    query = (
        select(
            Alert.kind,
            func.count(case((Feedback.rating > 0, 1))).label("up"),
            func.count(case((Feedback.rating < 0, 1))).label("down"),
        )
        .join(Alert, Alert.id == Feedback.alert_id)
        .group_by(Alert.kind)
        .order_by(Alert.kind)
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(query)).all()
    return [FeedbackCount(kind=row.kind, up=row.up, down=row.down) for row in rows]


async def evaluation_counts(engine: AsyncEngine, pk: uuid.UUID) -> EvaluationCounts:
    async with engine.connect() as conn:
        rows = await conn.scalars(
            select(TriggerEvaluation.decisions).where(TriggerEvaluation.stream_id == pk)
        )
        stages = [d["stage"] for decisions in rows for d in decisions]
    return EvaluationCounts(verified=stages.count("verifier"), escalated=stages.count("confirmer"))


async def playback_started_at(engine: AsyncEngine, capture_id: str) -> datetime | None:
    async with engine.connect() as conn:
        return await conn.scalar(
            select(CaptureSession.started_at).where(CaptureSession.id == capture_id)
        )
