import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_api.auth import CurrentUser
from stakeout_api.errors import ApiError
from stakeout_api.streams import StreamRequest, register
from stakeout_shared.db import TRIGGER_DELETED, Follow, Stream, Trigger

router = APIRouter(prefix="/v1/follows")


class FollowedStream(BaseModel):
    id: uuid.UUID
    stream_id: str
    platform: str
    url: str
    title: str | None
    status: str


class FollowOut(BaseModel):
    id: uuid.UUID
    stream: FollowedStream
    auto_alerts: bool | None
    hype_alerts: bool
    push: bool
    telegram: bool
    created_at: datetime


class FollowList(BaseModel):
    items: list[FollowOut]


class FollowRequest(StreamRequest):
    capture: Literal["browser"] | None = None


class FollowPatch(BaseModel):
    auto_alerts: bool | None = None
    hype_alerts: bool = True
    push: bool = True
    telegram: bool = True


def _out(follow: Follow, stream: Stream) -> FollowOut:
    return FollowOut(
        id=follow.id,
        stream=FollowedStream(
            id=stream.id,
            stream_id=stream.stream_id,
            platform=stream.platform,
            url=stream.url,
            title=stream.title,
            status=stream.status,
        ),
        auto_alerts=follow.auto_alerts,
        hype_alerts=follow.hype_alerts,
        push=follow.push,
        telegram=follow.telegram,
        created_at=follow.created_at,
    )


def _not_found(stream: uuid.UUID) -> ApiError:
    return ApiError(404, "FOLLOW_NOT_FOUND", "You don't follow that stream.", {"id": str(stream)})


@router.post("", status_code=201)
async def follow_stream(
    body: FollowRequest,
    request: Request,
    response: Response,
    user: CurrentUser,
) -> FollowOut:
    registered, _ = await register(request, body.url, browser=body.capture == "browser")
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        inserted = await db.scalar(
            insert(Follow)
            .values(user_id=user, stream_id=registered.id)
            .on_conflict_do_nothing(index_elements=[Follow.user_id, Follow.stream_id])
            .returning(Follow.id)
        )
        follow = await db.scalar(
            select(Follow).where(Follow.user_id == user, Follow.stream_id == registered.id)
        )
        stream = await db.get(Stream, registered.id)
        assert follow is not None and stream is not None
        if inserted is None:
            response.status_code = 200
        return _out(follow, stream)


@router.get("")
async def list_follows(request: Request, user: CurrentUser) -> FollowList:
    async with AsyncSession(request.app.state.engine) as db:
        rows = await db.execute(
            select(Follow, Stream)
            .join(Stream, Stream.id == Follow.stream_id)
            .where(Follow.user_id == user)
            .order_by(Follow.created_at, Follow.id)
        )
        return FollowList(items=[_out(follow, stream) for follow, stream in rows])


@router.patch("/{stream_uuid}")
async def update_follow(
    stream_uuid: uuid.UUID,
    body: FollowPatch,
    request: Request,
    user: CurrentUser,
) -> FollowOut:
    changes = body.model_dump(include=body.model_fields_set)
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        if changes:
            await db.execute(
                update(Follow)
                .where(Follow.user_id == user, Follow.stream_id == stream_uuid)
                .values(**changes)
            )
        row = (
            await db.execute(
                select(Follow, Stream)
                .join(Stream, Stream.id == Follow.stream_id)
                .where(Follow.user_id == user, Follow.stream_id == stream_uuid)
            )
        ).first()
        if row is None:
            raise _not_found(stream_uuid)
        return _out(*row)


@router.delete("/{stream_uuid}", status_code=204)
async def unfollow(stream_uuid: uuid.UUID, request: Request, user: CurrentUser) -> Response:
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        deleted = await db.scalar(
            delete(Follow)
            .where(Follow.user_id == user, Follow.stream_id == stream_uuid)
            .returning(Follow.id)
        )
        if deleted is not None:
            await db.execute(
                update(Trigger)
                .where(
                    Trigger.user_id == user,
                    Trigger.stream_id == stream_uuid,
                    Trigger.status != TRIGGER_DELETED,
                )
                .values(status=TRIGGER_DELETED)
            )
    if deleted is None:
        raise _not_found(stream_uuid)
    return Response(status_code=204)
