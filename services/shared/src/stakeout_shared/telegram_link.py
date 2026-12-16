import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, auto

from sqlalchemy import and_, delete, exists, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import aliased

from stakeout_shared.db import (
    ALERT_AUTOMATIC,
    ALERT_HYPE,
    MAX_SAVED_TRIGGERS,
    TRIGGER_ACTIVE,
    TRIGGER_DELETED,
    TRIGGER_DRAFT,
    TRIGGER_PAUSED,
    Alert,
    AlertDelivery,
    AuthIdentity,
    Feedback,
    Follow,
    PushSubscription,
    TelegramLinkCode,
    Trigger,
    User,
)

CODE_TTL = timedelta(minutes=10)


class LinkOutcome(Enum):
    CONNECTED = auto()
    ALREADY_CONNECTED = auto()
    MERGED = auto()
    TAKEN = auto()
    EXPIRED = auto()


@dataclass(frozen=True)
class LinkResult:
    outcome: LinkOutcome
    # What a merge brought over.
    streams: int = 0
    triggers: int = 0


def _hashed(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


async def create_link_code(engine: AsyncEngine, user_id: uuid.UUID) -> tuple[str, datetime]:
    # 24 bytes is 32 base64url characters; Telegram allows 64 in a start parameter.
    code = secrets.token_urlsafe(24)
    statement = insert(TelegramLinkCode).values(
        code_hash=_hashed(code), user_id=user_id, expires_at=func.now() + CODE_TTL
    )
    async with engine.begin() as connection:
        expires_at = await connection.scalar(statement.returning(TelegramLinkCode.expires_at))
    assert expires_at is not None
    return code, expires_at


async def _draft_over_limit(db: AsyncSession, old: uuid.UUID, web: uuid.UUID) -> None:
    for stream in await db.scalars(select(Follow.stream_id).where(Follow.user_id == web)):
        saved = (
            Trigger.stream_id == stream,
            Trigger.status.in_((TRIGGER_ACTIVE, TRIGGER_PAUSED)),
        )
        kept = await db.scalar(
            select(func.count()).select_from(Trigger).where(Trigger.user_id == web, *saved)
        )
        over = (
            select(Trigger.id)
            .where(Trigger.user_id == old, *saved)
            .order_by(Trigger.created_at, Trigger.id)
            .offset(max(MAX_SAVED_TRIGGERS - (kept or 0), 0))
        )
        await db.execute(update(Trigger).where(Trigger.id.in_(over)).values(status=TRIGGER_DRAFT))


async def _drop_duplicates(db: AsyncSession, old: uuid.UUID, web: uuid.UUID) -> None:
    mine = aliased(Alert)
    same_event = or_(
        and_(Alert.kind == ALERT_AUTOMATIC, mine.moment_id == Alert.moment_id),
        and_(
            Alert.kind == ALERT_HYPE,
            mine.stream_id == Alert.stream_id,
            mine.hype_window_start == Alert.hype_window_start,
        ),
    )
    duplicates = list(
        await db.scalars(
            select(Alert.id).where(
                Alert.user_id == old,
                exists().where(mine.user_id == web, mine.kind == Alert.kind, same_event),
            )
        )
    )
    for table in (AlertDelivery, Feedback):
        await db.execute(delete(table).where(table.alert_id.in_(duplicates)))
    await db.execute(delete(Alert).where(Alert.id.in_(duplicates)))
    rated = select(Feedback.moment_id).where(
        Feedback.user_id == web, Feedback.moment_id.is_not(None)
    )
    await db.execute(delete(Feedback).where(Feedback.user_id == old, Feedback.moment_id.in_(rated)))


async def _merge(db: AsyncSession, old: User, web: User) -> LinkResult:
    follows = list(
        await db.scalars(
            select(Follow)
            .where(Follow.user_id.in_((old.id, web.id)))
            .order_by(Follow.id)
            .with_for_update()
        )
    )
    theirs = [follow for follow in follows if follow.user_id == old.id]
    ours = {follow.stream_id for follow in follows if follow.user_id == web.id}
    triggers = await db.scalar(
        select(func.count())
        .select_from(Trigger)
        .where(Trigger.user_id == old.id, Trigger.status != TRIGGER_DELETED)
    )
    await _draft_over_limit(db, old.id, web.id)
    await _drop_duplicates(db, old.id, web.id)
    await db.execute(delete(Follow).where(Follow.user_id == old.id, Follow.stream_id.in_(ours)))
    for table in (Follow, Trigger, Alert, Feedback, PushSubscription):
        await db.execute(update(table).where(table.user_id == old.id).values(user_id=web.id))
    await db.execute(delete(TelegramLinkCode).where(TelegramLinkCode.user_id == old.id))
    await db.execute(delete(User).where(User.id == old.id))
    return LinkResult(LinkOutcome.MERGED, streams=len(theirs), triggers=triggers or 0)


async def link_telegram(
    engine: AsyncEngine, code: str, telegram_user_id: int, chat_id: int
) -> LinkResult:
    async with AsyncSession(engine) as db, db.begin():
        # The update takes the row lock, so two taps of one link can't both use the code.
        web_id = await db.scalar(
            update(TelegramLinkCode)
            .where(
                TelegramLinkCode.code_hash == _hashed(code),
                TelegramLinkCode.used_at.is_(None),
                TelegramLinkCode.expires_at > func.now(),
            )
            .values(used_at=func.now())
            .returning(TelegramLinkCode.user_id)
        )
        if web_id is None:
            return LinkResult(LinkOutcome.EXPIRED)
        users = list(
            await db.scalars(
                select(User)
                .where(or_(User.id == web_id, User.telegram_user_id == telegram_user_id))
                .order_by(User.id)
                .with_for_update()
            )
        )
        web = next(user for user in users if user.id == web_id)
        owner = next((user for user in users if user.telegram_user_id == telegram_user_id), None)
        result = LinkResult(LinkOutcome.CONNECTED)
        if owner is web:
            result = LinkResult(LinkOutcome.ALREADY_CONNECTED)
        elif owner is not None:
            identity = select(AuthIdentity.id).where(AuthIdentity.user_id == owner.id).limit(1)
            if owner.email is not None or await db.scalar(identity) is not None:
                return LinkResult(LinkOutcome.TAKEN)
            result = await _merge(db, owner, web)
        web.telegram_user_id = telegram_user_id
        web.telegram_chat_id = chat_id
        return result
