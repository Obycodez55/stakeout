import base64
import binascii
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Literal

import structlog
from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, literal_column, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_api.auth import CurrentUser, current_user
from stakeout_api.errors import ApiError
from stakeout_contracts import CaptureRequested
from stakeout_shared.bus import CAPTURE_REQUESTED, publish
from stakeout_shared.capture_switch import capture_enabled
from stakeout_shared.db import (
    STREAM_LIVE,
    CaptureSession,
    Feedback,
    Follow,
    HypePoint,
    Moment,
    Stream,
    uuid7,
)
from stakeout_shared.platforms import (
    ResolvedStream,
    StreamNotLiveError,
    UnsupportedUrlError,
    deep_link,
    parse_url,
)
from stakeout_shared.settings import Settings

Resolve = Callable[[str], Awaitable[ResolvedStream]]
CaptureState = Literal["capturing", "stalled", "none"]

STALLED_AFTER = timedelta(seconds=30)
MAX_PREVIEWS_PER_MINUTE = 30

router = APIRouter(prefix="/v1/streams")
log = structlog.get_logger("stakeout.api.streams")


class StreamRequest(BaseModel):
    url: str


class Capture(BaseModel):
    state: CaptureState
    capture_id: str | None
    last_heartbeat_at: datetime | None


class StreamOut(BaseModel):
    id: uuid.UUID
    stream_id: str
    platform: str
    url: str
    title: str | None
    status: str
    broadcast_started_at: datetime | None
    origin_stream_id: str | None
    start_offset: float | None
    created_at: datetime
    updated_at: datetime
    capture: Capture
    hype_end: int | None = None


def capture_state(
    session: CaptureSession | None, now: datetime
) -> tuple[CaptureState, str | None, datetime | None]:
    if session is None:
        return "none", None, None
    last_sign_of_life = session.last_heartbeat_at or session.started_at
    state: CaptureState = "stalled" if now - last_sign_of_life > STALLED_AFTER else "capturing"
    return state, session.id, session.last_heartbeat_at


async def stream_out(db: AsyncSession, stream: Stream) -> StreamOut:
    session = await db.scalar(
        select(CaptureSession).where(
            CaptureSession.stream_id == stream.id, CaptureSession.ended_at.is_(None)
        )
    )
    state, capture_id, heartbeat = capture_state(session, datetime.now(UTC))
    # By `window_start`, so the unique index answers it however long the stream is.
    hype_end = await db.scalar(
        select(HypePoint.window_end)
        .where(HypePoint.stream_id == stream.id)
        .order_by(HypePoint.window_start.desc())
        .limit(1)
    )
    return StreamOut(
        id=stream.id,
        stream_id=stream.stream_id,
        platform=stream.platform,
        url=stream.url,
        title=stream.title,
        status=stream.status,
        broadcast_started_at=stream.broadcast_started_at,
        origin_stream_id=stream.origin_stream_id,
        start_offset=stream.start_offset,
        created_at=stream.created_at,
        updated_at=stream.updated_at,
        capture=Capture(state=state, capture_id=capture_id, last_heartbeat_at=heartbeat),
        hype_end=hype_end,
    )


def stream_not_found(id: uuid.UUID) -> ApiError:
    return ApiError(404, "STREAM_NOT_FOUND", "There's no stream with that id.", {"id": str(id)})


def _not_live(details: dict[str, str]) -> ApiError:
    return ApiError(409, "STREAM_NOT_LIVE", "This stream isn't live right now.", details)


def _unsupported(url: str) -> ApiError:
    return ApiError(
        422,
        "STREAM_URL_UNSUPPORTED",
        "That link isn't a YouTube, Twitch or HLS stream Stakeout can watch.",
        {"url": url},
    )


async def register(request: Request, url: str) -> tuple[StreamOut, bool]:
    resolve: Resolve = request.app.state.resolve
    settings: Settings = request.app.state.settings
    redis = request.app.state.redis
    try:
        platform = parse_url(url).platform
    except UnsupportedUrlError as exc:
        raise _unsupported(url) from exc
    if not await capture_enabled(redis, settings.capture, platform):
        raise ApiError(
            503,
            "CAPTURE_DISABLED",
            "Capture is turned off for this platform right now.",
            {"platform": platform},
        )
    try:
        resolved = await resolve(url)
    except UnsupportedUrlError as exc:
        raise _unsupported(url) from exc
    except StreamNotLiveError as exc:
        log.info("streams.not_live", url=url, reason=str(exc))
        raise _not_live({}) from exc
    if not resolved.live:
        raise _not_live({"stream_id": resolved.stream_id})

    async with AsyncSession(request.app.state.engine) as db, db.begin():
        inserted = await db.scalar(
            insert(Stream)
            .values(
                stream_id=resolved.stream_id,
                platform=resolved.platform,
                url=resolved.url,
                title=resolved.title,
                broadcast_started_at=resolved.broadcast_started_at,
                status=STREAM_LIVE,
            )
            .on_conflict_do_nothing(index_elements=[Stream.stream_id])
            .returning(Stream.id)
        )
        stream = await db.scalar(select(Stream).where(Stream.stream_id == resolved.stream_id))
        assert stream is not None
        if inserted is None and stream.status != STREAM_LIVE:
            await db.execute(
                update(Stream)
                .where(Stream.id == stream.id)
                .values(status=STREAM_LIVE, updated_at=func.now())
            )
            await db.refresh(stream)
        started_at = stream.broadcast_started_at
        out = await stream_out(db, stream)
    if out.capture.state == "none":
        request_id = str(uuid7())
        await publish(
            redis,
            CAPTURE_REQUESTED,
            "CaptureRequested",
            request_id,
            CaptureRequested(
                request_id=request_id,
                stream_id=resolved.stream_id,
                media_url=resolved.media_url,
                broadcast_started_at=started_at,
            ),
            settings.bus,
        )
    return out, inserted is not None


class KnownStream(BaseModel):
    id: uuid.UUID
    followers: int
    following: bool


class StreamPreview(BaseModel):
    stream_id: str | None
    platform: str
    title: str | None
    live: bool
    capture_enabled: bool
    stream: KnownStream | None


async def _count_preview(request: Request, user: uuid.UUID) -> None:
    key = f"stakeout:previews:{user}"
    async with request.app.state.redis.pipeline() as pipe:
        pipe.set(key, 0, ex=60, nx=True)
        pipe.incr(key)
        _, previews = await pipe.execute()
    if previews > MAX_PREVIEWS_PER_MINUTE:
        raise ApiError(
            429,
            "PREVIEW_LIMIT",
            "That's too many links in a minute. Wait a moment and try again.",
            {"limit": MAX_PREVIEWS_PER_MINUTE},
        )


async def _known_stream(request: Request, stream_id: str, user: uuid.UUID) -> KnownStream | None:
    async with AsyncSession(request.app.state.engine) as db:
        row = (
            await db.execute(
                select(
                    Stream.id,
                    func.count(Follow.id),
                    func.count(Follow.id).filter(Follow.user_id == user),
                )
                .outerjoin(Follow, Follow.stream_id == Stream.id)
                .where(Stream.stream_id == stream_id)
                .group_by(Stream.id)
            )
        ).first()
    if row is None:
        return None
    id, followers, own = row
    return KnownStream(id=id, followers=followers, following=own > 0)


@router.post("/preview")
async def preview_stream(body: StreamRequest, request: Request, user: CurrentUser) -> StreamPreview:
    resolve: Resolve = request.app.state.resolve
    settings: Settings = request.app.state.settings
    try:
        parsed = parse_url(body.url)
        await _count_preview(request, user)
        resolved = await resolve(body.url)
    except UnsupportedUrlError as exc:
        raise _unsupported(body.url) from exc
    except StreamNotLiveError as exc:
        log.info("streams.not_live", url=body.url, reason=str(exc))
        resolved = None
    stream_id = resolved.stream_id if resolved else parsed.stream_id
    return StreamPreview(
        stream_id=stream_id,
        platform=parsed.platform,
        title=resolved.title if resolved else None,
        live=resolved.live if resolved else False,
        capture_enabled=await capture_enabled(
            request.app.state.redis, settings.capture, parsed.platform
        ),
        stream=await _known_stream(request, stream_id, user) if stream_id else None,
    )


@router.post("", status_code=201, dependencies=[Depends(current_user)])
async def register_stream(body: StreamRequest, request: Request, response: Response) -> StreamOut:
    out, created = await register(request, body.url)
    if not created:
        response.status_code = 200
    return out


@router.get("/{id}", dependencies=[Depends(current_user)])
async def get_stream(id: uuid.UUID, request: Request) -> StreamOut:
    async with AsyncSession(request.app.state.engine) as db:
        stream = await db.get(Stream, id)
        if stream is None:
            raise stream_not_found(id)
        return await stream_out(db, stream)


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
