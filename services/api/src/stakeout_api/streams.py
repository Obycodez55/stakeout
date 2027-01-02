import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Literal

import structlog
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_api.auth import CurrentUser, current_user
from stakeout_api.errors import ApiError
from stakeout_contracts import CaptureRequested
from stakeout_shared.bus import CAPTURE_REQUESTED, publish
from stakeout_shared.capture_switch import capture_enabled
from stakeout_shared.db import (
    STREAM_CAPTURE_DISABLED,
    STREAM_ERROR,
    STREAM_LIVE,
    CaptureSession,
    Follow,
    HypePoint,
    Stream,
    uuid7,
)
from stakeout_shared.platforms import (
    ParsedUrl,
    ResolvedStream,
    StreamNotLiveError,
    UnsupportedUrlError,
    parse_url,
)
from stakeout_shared.settings import Settings

Resolve = Callable[[str], Awaitable[ResolvedStream]]
CaptureState = Literal["capturing", "stalled", "none"]

STALLED_AFTER = timedelta(seconds=30)
RESOLVE_TIMEOUT_SECONDS = 30.0
# A broadcast that hasn't ended can still be followed after the server stops capturing it.
JOINABLE = (STREAM_LIVE, STREAM_CAPTURE_DISABLED, STREAM_ERROR)
# A stream keeps its status after its broadcast is over unless capture saw the end, so only
# recent capture shows that a channel is still on the broadcast in the database.
KNOWN_LIVE_WITHIN = timedelta(minutes=5)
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


# yt-dlp limits each of its requests but not their number, which has run to minutes. The thread
# carries on; only the caller stops waiting.
async def _resolve(request: Request, url: str) -> ResolvedStream:
    resolve: Resolve = request.app.state.resolve
    try:
        async with asyncio.timeout(RESOLVE_TIMEOUT_SECONDS):
            return await resolve(url)
    except TimeoutError as exc:
        log.warning("streams.resolve_timed_out", url=url)
        raise ApiError(
            504,
            "PLATFORM_TIMEOUT",
            "The platform took too long to answer. Try again in a moment.",
        ) from exc


async def _joinable(db: AsyncSession, parsed: ParsedUrl) -> Stream | None:
    if parsed.stream_id is not None:
        same = Stream.stream_id == parsed.stream_id
    elif parsed.platform == "twitch":
        # The address has no broadcast id, so the channel's newest broadcast stands for it.
        same = Stream.url == parsed.url
    else:
        return None
    stream = await db.scalar(select(Stream).where(same).order_by(Stream.id.desc()).limit(1))
    return stream if stream is not None and stream.status in JOINABLE else None


async def _captured_recently(db: AsyncSession, stream: Stream) -> bool:
    seen = await db.scalar(
        select(
            func.max(
                func.coalesce(
                    CaptureSession.ended_at,
                    CaptureSession.last_heartbeat_at,
                    CaptureSession.started_at,
                )
            )
        ).where(CaptureSession.stream_id == stream.id)
    )
    return seen is not None and datetime.now(UTC) - seen <= KNOWN_LIVE_WITHIN


async def _join_unchecked(request: Request, parsed: ParsedUrl) -> StreamOut:
    # A YouTube id names one broadcast, so a known one is right however long ago it was captured.
    if parsed.platform == "youtube":
        async with AsyncSession(request.app.state.engine) as db:
            if stream := await _joinable(db, parsed):
                return await stream_out(db, stream)
    raise ApiError(503, "STREAM_UNCHECKABLE", "Stakeout can't check this stream right now.")


async def register(request: Request, url: str, *, browser: bool = False) -> tuple[StreamOut, bool]:
    settings: Settings = request.app.state.settings
    redis = request.app.state.redis
    try:
        parsed = parse_url(url)
    except UnsupportedUrlError as exc:
        raise _unsupported(url) from exc
    platform = parsed.platform
    if browser:
        # The platform may be blocking the server, which is when a browser is needed.
        async with AsyncSession(request.app.state.engine) as db:
            stream = await _joinable(db, parsed)
            if stream and await _captured_recently(db, stream):
                return await stream_out(db, stream), False
    elif not await capture_enabled(redis, settings.capture, platform):
        raise ApiError(
            503,
            "CAPTURE_DISABLED",
            "Capture is turned off for this platform right now.",
            {"platform": platform},
        )
    try:
        resolved = await _resolve(request, url)
    except UnsupportedUrlError as exc:
        raise _unsupported(url) from exc
    except StreamNotLiveError as exc:
        log.info("streams.not_live", url=url, reason=str(exc))
        # yt-dlp fails the same way when blocked, and the viewer can see that it's live.
        if browser:
            return await _join_unchecked(request, parsed), False
        raise _not_live({}) from exc
    except ApiError as exc:
        if browser and exc.code == "PLATFORM_TIMEOUT":
            return await _join_unchecked(request, parsed), False
        raise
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
    settings: Settings = request.app.state.settings
    try:
        parsed = parse_url(body.url)
        await _count_preview(request, user)
        resolved = await _resolve(request, body.url)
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
