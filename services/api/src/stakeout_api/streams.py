import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Literal

import structlog
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_api.errors import ApiError
from stakeout_shared.db import STREAM_LIVE, CaptureSession, Stream
from stakeout_shared.platforms import ResolvedStream, StreamNotLiveError, UnsupportedUrlError

Resolve = Callable[[str], Awaitable[ResolvedStream]]
CaptureState = Literal["capturing", "stalled", "none"]

STALLED_AFTER = timedelta(seconds=30)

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


def capture_state(
    session: CaptureSession | None, now: datetime
) -> tuple[CaptureState, str | None, datetime | None]:
    if session is None:
        return "none", None, None
    last_sign_of_life = session.last_heartbeat_at or session.started_at
    state: CaptureState = "stalled" if now - last_sign_of_life > STALLED_AFTER else "capturing"
    return state, session.id, session.last_heartbeat_at


async def _stream_out(db: AsyncSession, stream: Stream) -> StreamOut:
    session = await db.scalar(
        select(CaptureSession).where(
            CaptureSession.stream_id == stream.id, CaptureSession.ended_at.is_(None)
        )
    )
    state, capture_id, heartbeat = capture_state(session, datetime.now(UTC))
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
    )


def _not_live(details: dict[str, str]) -> ApiError:
    return ApiError(409, "STREAM_NOT_LIVE", "This stream isn't live right now.", details)


@router.post("", status_code=201)
async def register_stream(body: StreamRequest, request: Request, response: Response) -> StreamOut:
    resolve: Resolve = request.app.state.resolve
    try:
        resolved = await resolve(body.url)
    except UnsupportedUrlError as exc:
        raise ApiError(
            422,
            "STREAM_URL_UNSUPPORTED",
            "That link isn't a YouTube, Twitch or HLS stream Stakeout can watch.",
            {"url": body.url},
        ) from exc
    except StreamNotLiveError as exc:
        log.info("streams.not_live", url=body.url, reason=str(exc))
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
        if inserted is None:
            response.status_code = 200
        return await _stream_out(db, stream)


@router.get("/{id}")
async def get_stream(id: uuid.UUID, request: Request) -> StreamOut:
    async with AsyncSession(request.app.state.engine) as db:
        stream = await db.get(Stream, id)
        if stream is None:
            raise ApiError(
                404, "STREAM_NOT_FOUND", "There's no stream with that id.", {"id": str(id)}
            )
        return await _stream_out(db, stream)
