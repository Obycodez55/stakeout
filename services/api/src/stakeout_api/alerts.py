import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_api.auth import CurrentUser
from stakeout_api.errors import ApiError
from stakeout_shared.db import Alert, Feedback

router = APIRouter(prefix="/v1")


class AlertOut(BaseModel):
    id: uuid.UUID
    stream_id: uuid.UUID
    kind: str
    trigger_id: uuid.UUID | None
    moment_id: uuid.UUID | None
    stream_time: float
    title: str
    context: str | None
    quote: str | None
    deep_link: str | None
    decision: dict[str, Any]
    source_created_at: datetime
    created_at: datetime


class AlertList(BaseModel):
    items: list[AlertOut]
    next_cursor: str | None


def _decode_cursor(cursor: str) -> uuid.UUID:
    try:
        return uuid.UUID(cursor)
    except ValueError as exc:
        raise ApiError(
            422, "REQUEST_INVALID", "The cursor isn't valid.", {"cursor": cursor}
        ) from exc


@router.get("/alerts")
async def list_alerts(
    request: Request,
    user: CurrentUser,
    stream_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: int = Query(20, ge=1, le=100),
) -> AlertList:
    query = select(Alert).where(Alert.user_id == user)
    if stream_id is not None:
        query = query.where(Alert.stream_id == stream_id)
    if cursor:
        query = query.where(Alert.id < _decode_cursor(cursor))
    async with AsyncSession(request.app.state.engine) as db:
        alerts = list(await db.scalars(query.order_by(Alert.id.desc()).limit(limit + 1)))
    page = alerts[:limit]
    return AlertList(
        items=[AlertOut.model_validate(a, from_attributes=True) for a in page],
        next_cursor=str(page[-1].id) if len(alerts) > limit else None,
    )


class FeedbackIn(BaseModel):
    rating: Literal[1, -1]
    channel: Literal["telegram", "web"] = "telegram"


class FeedbackOut(BaseModel):
    alert_id: uuid.UUID
    rating: int


@router.post("/alerts/{alert_id}/feedback")
async def give_feedback(
    alert_id: uuid.UUID, body: FeedbackIn, request: Request, user: CurrentUser
) -> FeedbackOut:
    async with AsyncSession(request.app.state.engine) as db, db.begin():
        owned = select(Alert.id).where(Alert.id == alert_id, Alert.user_id == user)
        if await db.scalar(owned) is None:
            raise ApiError(404, "ALERT_NOT_FOUND", "That alert is gone.", {"id": str(alert_id)})
        await db.execute(
            insert(Feedback)
            .values(user_id=user, alert_id=alert_id, rating=body.rating, channel=body.channel)
            .on_conflict_do_update(
                index_elements=[Feedback.user_id, Feedback.alert_id],
                set_={"rating": body.rating, "channel": body.channel, "updated_at": func.now()},
            )
        )
    return FeedbackOut(alert_id=alert_id, rating=body.rating)
