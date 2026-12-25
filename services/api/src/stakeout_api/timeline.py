"""What a stream has produced: its moments and its hype."""

import base64
import binascii
import json
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, literal_column, select, tuple_
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_api.auth import CurrentUser, current_user
from stakeout_api.errors import ApiError
from stakeout_api.streams import stream_not_found
from stakeout_shared.db import Feedback, HypePoint, Moment, Stream
from stakeout_shared.platforms import deep_link

router = APIRouter(prefix="/v1/streams")


class Evidence(BaseModel):
    type: str
    capture_id: str
    seq: int
    stream_time: float
    quote: str


class MomentOut(BaseModel):
    id: uuid.UUID
    kind: str
    title: str
    detail: str
    stream_time_start: float
    stream_time_end: float
    confidence: float
    evidence: list[Evidence]
    deep_link: str | None
    hype: int | None


class TimelineItem(MomentOut):
    # Not on MomentOut: the live `moment` event is shared by every viewer.
    my_rating: int | None


class Timeline(BaseModel):
    items: list[TimelineItem]
    next_cursor: str | None


def encode_cursor(stream_time_start: float, moment_id: uuid.UUID) -> str:
    raw = json.dumps([stream_time_start, str(moment_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[float, uuid.UUID]:
    try:
        start, moment_id = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        return float(start), uuid.UUID(moment_id)
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ApiError(
            422, "REQUEST_INVALID", "The cursor isn't valid.", {"cursor": cursor}
        ) from exc


async def _ratings(
    engine: AsyncEngine, user: uuid.UUID, moments: list[Moment]
) -> dict[uuid.UUID, int]:
    async with AsyncSession(engine) as db:
        rows = await db.execute(
            select(Feedback.moment_id, Feedback.rating).where(
                Feedback.user_id == user, Feedback.moment_id.in_([m.id for m in moments])
            )
        )
        return {moment_id: rating for moment_id, rating in rows if moment_id is not None}


@router.get("/{id}/timeline")
async def get_timeline(
    id: uuid.UUID,
    request: Request,
    user: CurrentUser,
    order: Literal["asc", "desc"] = "asc",
    start_at: float | None = Query(None, ge=0),
    cursor: str | None = None,
    limit: int = Query(20, ge=1, le=100),
) -> Timeline:
    after = decode_cursor(cursor) if cursor else None
    async with AsyncSession(request.app.state.engine) as db:
        stream = await db.get(Stream, id)
        if stream is None:
            raise stream_not_found(id)
        query = select(Moment).where(Moment.stream_id == id)
        keys = (Moment.stream_time_start, Moment.id)
        newest_first = order == "desc"
        if start_at is not None:
            start = Moment.stream_time_start
            query = query.where(start <= start_at if newest_first else start >= start_at)
        if after:
            key, seen = tuple_(*keys), tuple_(*after)
            query = query.where(key < seen if newest_first else key > seen)
        ordering = [k.desc() for k in keys] if newest_first else list(keys)
        moments = list(await db.scalars(query.order_by(*ordering).limit(limit + 1)))
    page = moments[:limit]
    ratings = await _ratings(request.app.state.engine, user, page)
    return Timeline(
        items=[
            TimelineItem(**item.model_dump(), my_rating=ratings.get(item.id))
            for item in await moment_items(request.app.state.engine, stream, page)
        ],
        next_cursor=encode_cursor(page[-1].stream_time_start, page[-1].id)
        if len(moments) > limit
        else None,
    )


async def moment_items(
    engine: AsyncEngine, stream: Stream, moments: list[Moment]
) -> list[MomentOut]:
    points = await _hype_over(engine, stream.id, moments)
    return [
        MomentOut(
            id=m.id,
            kind=m.kind,
            title=m.title,
            detail=m.detail,
            stream_time_start=m.stream_time_start,
            stream_time_end=m.stream_time_end,
            confidence=m.confidence,
            evidence=[Evidence.model_validate(e) for e in m.evidence],
            deep_link=deep_link(
                stream.stream_id,
                stream.origin_stream_id,
                stream.start_offset,
                m.stream_time_start,
                anchored=stream.broadcast_started_at is not None,
            ),
            hype=max(
                (
                    score
                    for start, end, score in points
                    if start < max(m.stream_time_end, m.stream_time_start + 1e-9)
                    and end > m.stream_time_start
                ),
                default=None,
            ),
        )
        for m in moments
    ]


async def _hype_over(
    engine: AsyncEngine, stream: uuid.UUID, moments: list[Moment]
) -> list[tuple[int, int, int]]:
    if not moments:
        return []
    low = min(m.stream_time_start for m in moments)
    high = max(m.stream_time_end for m in moments)
    async with AsyncSession(engine) as db:
        rows = await db.execute(
            select(HypePoint.window_start, HypePoint.window_end, HypePoint.score).where(
                HypePoint.stream_id == stream,
                HypePoint.window_end > low,
                HypePoint.window_start <= high,
            )
        )
        return [(start, end, score) for start, end, score in rows]


class HypePointOut(BaseModel):
    window_start: int
    window_end: int
    score: int


class HypeSeries(BaseModel):
    items: list[HypePointOut]


MAX_HYPE_POINTS = 2000


@router.get("/{id}/hype", dependencies=[Depends(current_user)])
async def get_hype(
    id: uuid.UUID,
    request: Request,
    from_: float | None = Query(None, alias="from", ge=0),
    to: float | None = Query(None, ge=0),
    bucket: int | None = Query(None, ge=10, le=600, multiple_of=10),
) -> HypeSeries:
    async with AsyncSession(request.app.state.engine) as db:
        if await db.get(Stream, id) is None:
            raise stream_not_found(id)
        if bucket is None:
            query = select(HypePoint.window_start, HypePoint.window_end, HypePoint.score)
        else:
            start = HypePoint.window_start // bucket * bucket
            # Grouped by position: a repeated expression gets new bind parameters.
            query = select(start, start + bucket, func.max(HypePoint.score)).group_by(
                literal_column("1"), literal_column("2")
            )
        query = query.where(HypePoint.stream_id == id)
        if from_ is not None:
            query = query.where(HypePoint.window_end > from_)
        if to is not None:
            query = query.where(HypePoint.window_start < to)
        rows = await db.execute(query.order_by(literal_column("1")).limit(MAX_HYPE_POINTS + 1))
        points = rows.all()
    if len(points) > MAX_HYPE_POINTS:
        raise ApiError(
            422,
            "REQUEST_INVALID",
            f"That range has more than {MAX_HYPE_POINTS} points. Ask for a shorter one.",
            {"limit": MAX_HYPE_POINTS},
        )
    return HypeSeries(
        items=[
            HypePointOut(window_start=start, window_end=end, score=score)
            for start, end, score in points
        ]
    )
