import uuid
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_evals.report import ModelUsage
from stakeout_shared.db import OUTCOME_ERROR, FuserRun, ModelCall, Moment, Stream, TranscriptChunk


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


async def model_usage(engine: AsyncEngine, pk: uuid.UUID) -> list[ModelUsage]:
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
        .where(ModelCall.stream_id == pk)
        .group_by(ModelCall.role, ModelCall.provider, ModelCall.model)
        .order_by(ModelCall.role, ModelCall.provider, ModelCall.model)
    )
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
