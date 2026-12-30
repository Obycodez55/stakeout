import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Protocol

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_api.auth import CurrentUser
from stakeout_api.errors import ApiError
from stakeout_shared.compiler import (
    COMPILER_VERSION,
    COOLDOWN_MAX_S,
    COOLDOWN_MIN_S,
    CompiledTrigger,
    CompilerFailedError,
)
from stakeout_shared.db import (
    MAX_SAVED_TRIGGERS,
    TRIGGER_ACTIVE,
    TRIGGER_DELETED,
    TRIGGER_DRAFT,
    TRIGGER_EXPIRED,
    TRIGGER_FIRED,
    TRIGGER_PAUSED,
    Follow,
    Stream,
    Trigger,
)

MAX_TEXT_LENGTH = 300
# each compile is a strong-tier model call
MAX_COMPILES_PER_HOUR = 20
SAVED = (TRIGGER_ACTIVE, TRIGGER_PAUSED)
TRANSITIONS = {
    (TRIGGER_DRAFT, TRIGGER_ACTIVE),
    (TRIGGER_ACTIVE, TRIGGER_PAUSED),
    (TRIGGER_PAUSED, TRIGGER_ACTIVE),
}

router = APIRouter(prefix="/v1")


class Compile(Protocol):
    async def __call__(
        self, text: str, *, title: str | None = None, stream_id: uuid.UUID
    ) -> CompiledTrigger: ...


TriggerText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEXT_LENGTH)
]
Kind = Literal["one_shot", "repeating"]


class TriggerRequest(BaseModel):
    text: TriggerText


class TriggerPatch(BaseModel):
    text: TriggerText | None = None
    kind: Kind | None = None
    cooldown_s: int | None = Field(
        None, ge=COOLDOWN_MIN_S, le=COOLDOWN_MAX_S, json_schema_extra={"deprecated": True}
    )
    status: str | None = None


class TriggerOut(BaseModel):
    id: uuid.UUID
    stream_id: uuid.UUID
    text: str
    compiled: dict[str, Any]
    compiler_version: str
    kind: str
    cooldown_s: int = Field(json_schema_extra={"deprecated": True})
    status: str
    last_fired_stream_time: float | None
    created_at: datetime
    updated_at: datetime


class TriggerList(BaseModel):
    items: list[TriggerOut]


def _out(trigger: Trigger) -> TriggerOut:
    return TriggerOut.model_validate(trigger, from_attributes=True)


def _not_found(trigger_id: uuid.UUID) -> ApiError:
    return ApiError(
        404, "TRIGGER_NOT_FOUND", "There's no trigger with that id.", {"id": str(trigger_id)}
    )


def _invalid_transition(message: str) -> ApiError:
    return ApiError(409, "INVALID_TRANSITION", message)


async def _find(
    db: AsyncSession, user: uuid.UUID, trigger_id: uuid.UUID, *, lock: bool = False
) -> Trigger:
    query = select(Trigger).where(
        Trigger.id == trigger_id, Trigger.user_id == user, Trigger.status != TRIGGER_DELETED
    )
    trigger = await db.scalar(query.with_for_update() if lock else query)
    if trigger is None:
        raise _not_found(trigger_id)
    return trigger


# Locking the follow serialises the limit count and keeps an unfollow from leaving a trigger behind.
async def _lock_follow(db: AsyncSession, user: uuid.UUID, stream: uuid.UUID) -> None:
    follow = await db.scalar(
        select(Follow.id)
        .where(Follow.user_id == user, Follow.stream_id == stream)
        .with_for_update()
    )
    if follow is None:
        raise ApiError(409, "NOT_FOLLOWING", "Follow the stream before adding triggers to it.")


async def _check_limit(db: AsyncSession, user: uuid.UUID, stream: uuid.UUID) -> None:
    saved = await db.scalar(
        select(func.count())
        .select_from(Trigger)
        .where(Trigger.user_id == user, Trigger.stream_id == stream, Trigger.status.in_(SAVED))
    )
    if (saved or 0) >= MAX_SAVED_TRIGGERS:
        raise ApiError(
            409,
            "TRIGGER_LIMIT",
            f"You can have at most {MAX_SAVED_TRIGGERS} triggers on a stream.",
            {"limit": MAX_SAVED_TRIGGERS},
        )


def _check_editable(status: str) -> None:
    if status == TRIGGER_EXPIRED:
        raise _invalid_transition("The stream this trigger was for has ended.")
    if status == TRIGGER_FIRED:
        raise _invalid_transition("This trigger has already fired. Create a new one.")


async def _count_compile(request: Request, user: uuid.UUID, stream: uuid.UUID) -> None:
    key = f"stakeout:compiles:{user}:{stream}"
    async with request.app.state.redis.pipeline() as pipe:
        pipe.set(key, 0, ex=3600, nx=True)
        pipe.incr(key)
        _, compiles = await pipe.execute()
    if compiles > MAX_COMPILES_PER_HOUR:
        raise ApiError(
            429,
            "COMPILE_LIMIT",
            "That's too many new or edited triggers on this stream. Try again within an hour.",
            {"limit": MAX_COMPILES_PER_HOUR},
        )


async def _compile(
    request: Request, text: str, user: uuid.UUID, stream: uuid.UUID
) -> CompiledTrigger:
    await _count_compile(request, user, stream)
    compile_: Compile = request.app.state.compile
    async with AsyncSession(request.app.state.engine) as db:
        title = await db.scalar(select(Stream.title).where(Stream.id == stream))
    try:
        compiled = await compile_(text, title=title, stream_id=stream)
    except CompilerFailedError as exc:
        raise ApiError(
            502, "COMPILER_FAILED", "We couldn't process that trigger. Try again."
        ) from exc
    if compiled.status == "unsupported":
        reason = compiled.reason or "That trigger isn't supported."
        raise ApiError(422, "TRIGGER_UNSUPPORTED", reason, {"reason": reason})
    return compiled


@router.post("/streams/{stream_uuid}/triggers", status_code=201)
async def create_trigger(
    stream_uuid: uuid.UUID, body: TriggerRequest, request: Request, user: CurrentUser
) -> TriggerOut:
    engine = request.app.state.engine
    async with AsyncSession(engine) as db, db.begin():
        await _lock_follow(db, user, stream_uuid)
        await _check_limit(db, user, stream_uuid)
    compiled = await _compile(request, body.text, user, stream_uuid)
    async with AsyncSession(engine, expire_on_commit=False) as db, db.begin():
        await _lock_follow(db, user, stream_uuid)
        trigger = Trigger(
            user_id=user,
            stream_id=stream_uuid,
            text=body.text,
            compiled=compiled.model_dump(),
            compiler_version=COMPILER_VERSION,
            kind=compiled.kind,
            cooldown_s=compiled.cooldown_s,
            status=TRIGGER_DRAFT,
        )
        db.add(trigger)
        await db.flush()
        await db.refresh(trigger)
    return _out(trigger)


@router.get("/streams/{stream_uuid}/triggers")
async def list_triggers(stream_uuid: uuid.UUID, request: Request, user: CurrentUser) -> TriggerList:
    async with AsyncSession(request.app.state.engine) as db:
        triggers = await db.scalars(
            select(Trigger)
            .where(
                Trigger.user_id == user,
                Trigger.stream_id == stream_uuid,
                Trigger.status != TRIGGER_DELETED,
            )
            .order_by(Trigger.created_at, Trigger.id)
        )
        return TriggerList(items=[_out(t) for t in triggers])


@router.patch("/triggers/{trigger_id}")
async def update_trigger(
    trigger_id: uuid.UUID, body: TriggerPatch, request: Request, user: CurrentUser
) -> TriggerOut:
    engine = request.app.state.engine
    async with AsyncSession(engine) as db:
        current = await _find(db, user, trigger_id)
    compiled = None
    if body.text is not None and body.text != current.text:
        if body.status is not None:
            raise _invalid_transition("New text returns the trigger to draft. Save it after.")
        _check_editable(current.status)
        async with AsyncSession(engine) as db, db.begin():
            await _lock_follow(db, user, current.stream_id)
        compiled = await _compile(request, body.text, user, current.stream_id)

    async with AsyncSession(engine, expire_on_commit=False) as db, db.begin():
        await _lock_follow(db, user, current.stream_id)
        trigger = await _find(db, user, trigger_id, lock=True)
        if compiled is not None:
            assert body.text is not None
            _check_editable(trigger.status)
            trigger.text = body.text
            trigger.compiled = compiled.model_dump()
            trigger.compiler_version = COMPILER_VERSION
            trigger.kind = compiled.kind
            trigger.cooldown_s = compiled.cooldown_s
            trigger.status = TRIGGER_DRAFT
        if body.status is not None:
            if (trigger.status, body.status) not in TRANSITIONS:
                raise _invalid_transition(f"A {trigger.status} trigger can't become {body.status}.")
            if body.status == TRIGGER_ACTIVE and trigger.status == TRIGGER_DRAFT:
                await _check_limit(db, user, trigger.stream_id)
            trigger.status = body.status
        if body.kind is not None:
            trigger.kind = body.kind
        if body.cooldown_s is not None:
            trigger.cooldown_s = body.cooldown_s
        await db.flush()
        await db.refresh(trigger)
    return _out(trigger)


@router.delete("/triggers/{trigger_id}", status_code=204)
async def delete_trigger(trigger_id: uuid.UUID, request: Request, user: CurrentUser) -> Response:
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        trigger = await _find(db, user, trigger_id, lock=True)
        trigger.status = TRIGGER_DELETED
    return Response(status_code=204)
