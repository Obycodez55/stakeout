import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, auto

from sqlalchemy import and_, delete, exists, func, insert, or_, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import aliased

from stakeout_shared.db import (
    ALERT_AUTOMATIC,
    ALERT_HYPE,
    DELIVERY_SKIPPED,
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
LINK_ATTEMPTS = 3
# Another write got in between: deadlock, serialisation failure, or a row added for the old user.
_RETRYABLE = {"40001", "40P01", "23503", "23505"}


class LinkOutcome(Enum):
    CONNECTED = auto()
    ALREADY_CONNECTED = auto()
    MERGED = auto()
    TAKEN = auto()
    EXPIRED = auto()


@dataclass(frozen=True)
class LinkResult:
    outcome: LinkOutcome
    # What a merge brings over.
    streams: int = 0
    triggers: int = 0
    # The web account an offer would connect to.
    account: str | None = None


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
    pairs = (
        await db.execute(
            select(Alert.id, mine.id)
            .join(mine, and_(mine.user_id == web, mine.kind == Alert.kind, same_event))
            .where(Alert.user_id == old)
        )
    ).all()
    duplicates = [duplicate for duplicate, _ in pairs]
    other = aliased(AlertDelivery)
    for duplicate, kept in pairs:
        # What was already sent stays on record, so the kept alert isn't sent there again.
        await db.execute(
            update(AlertDelivery)
            .where(
                AlertDelivery.alert_id == duplicate,
                AlertDelivery.status != DELIVERY_SKIPPED,
                ~exists().where(
                    other.alert_id == kept,
                    other.channel == AlertDelivery.channel,
                    other.target == AlertDelivery.target,
                ),
            )
            .values(alert_id=kept)
        )
    for table in (AlertDelivery, Feedback):
        await db.execute(delete(table).where(table.alert_id.in_(duplicates)))
    await db.execute(delete(Alert).where(Alert.id.in_(duplicates)))
    rated = select(Feedback.moment_id).where(
        Feedback.user_id == web, Feedback.moment_id.is_not(None)
    )
    await db.execute(delete(Feedback).where(Feedback.user_id == old, Feedback.moment_id.in_(rated)))


async def _moving(db: AsyncSession, old: uuid.UUID) -> tuple[int, int]:
    streams = await db.scalar(select(func.count()).select_from(Follow).where(Follow.user_id == old))
    triggers = await db.scalar(
        select(func.count())
        .select_from(Trigger)
        .where(Trigger.user_id == old, Trigger.status != TRIGGER_DELETED)
    )
    return streams or 0, triggers or 0


async def _signs_in(db: AsyncSession, user: User) -> bool:
    identity = select(AuthIdentity.id).where(AuthIdentity.user_id == user.id).limit(1)
    return user.email is not None or await db.scalar(identity) is not None


async def _merge(db: AsyncSession, old: User, web: User) -> LinkResult:
    follows = list(
        await db.scalars(
            select(Follow)
            .where(Follow.user_id.in_((old.id, web.id)))
            .order_by(Follow.id)
            .with_for_update()
        )
    )
    streams, triggers = await _moving(db, old.id)
    ours = {follow.stream_id for follow in follows if follow.user_id == web.id}
    await _draft_over_limit(db, old.id, web.id)
    await _drop_duplicates(db, old.id, web.id)
    await db.execute(delete(Follow).where(Follow.user_id == old.id, Follow.stream_id.in_(ours)))
    for table in (Follow, Trigger, Alert, Feedback, PushSubscription):
        await db.execute(update(table).where(table.user_id == old.id).values(user_id=web.id))
    await db.execute(delete(TelegramLinkCode).where(TelegramLinkCode.user_id == old.id))
    await db.execute(delete(User).where(User.id == old.id))
    return LinkResult(LinkOutcome.MERGED, streams=streams, triggers=triggers)


async def _used(db: AsyncSession, code: str, telegram_user_id: int) -> LinkResult:
    connected = await db.scalar(
        select(User.id)
        .join(TelegramLinkCode, TelegramLinkCode.user_id == User.id)
        .where(
            TelegramLinkCode.code_hash == _hashed(code), User.telegram_user_id == telegram_user_id
        )
    )
    return LinkResult(LinkOutcome.EXPIRED if connected is None else LinkOutcome.ALREADY_CONNECTED)


async def offer_telegram_link(engine: AsyncEngine, code: str, telegram_user_id: int) -> LinkResult:
    """What `link_telegram` would do, without doing it."""
    async with AsyncSession(engine) as db:
        web = await db.scalar(
            select(User)
            .join(TelegramLinkCode, TelegramLinkCode.user_id == User.id)
            .where(
                TelegramLinkCode.code_hash == _hashed(code),
                TelegramLinkCode.used_at.is_(None),
                TelegramLinkCode.expires_at > func.now(),
            )
        )
        if web is None or web.telegram_user_id == telegram_user_id:
            return await _used(db, code, telegram_user_id)
        owner = await db.scalar(select(User).where(User.telegram_user_id == telegram_user_id))
        if owner is None:
            return LinkResult(LinkOutcome.CONNECTED, account=web.email)
        if await _signs_in(db, owner):
            return LinkResult(LinkOutcome.TAKEN)
        streams, triggers = await _moving(db, owner.id)
        return LinkResult(LinkOutcome.MERGED, streams, triggers, web.email)


async def link_telegram(
    engine: AsyncEngine, code: str, telegram_user_id: int, chat_id: int
) -> LinkResult:
    attempt = 1
    while True:
        try:
            return await _link(engine, code, telegram_user_id, chat_id)
        except DBAPIError as exc:
            state = getattr(exc.orig, "sqlstate", None)
            if attempt == LINK_ATTEMPTS or state not in _RETRYABLE:
                raise
            attempt += 1


async def _link(engine: AsyncEngine, code: str, telegram_user_id: int, chat_id: int) -> LinkResult:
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
            return await _used(db, code, telegram_user_id)
        involved = or_(User.id == web_id, User.telegram_user_id == telegram_user_id)
        ids = list(await db.scalars(select(User.id).where(involved)))
        if len(ids) > 1:
            # Alert writers lock a follow or a trigger and then, through the alert's foreign key,
            # its user, so a merge has to lock in that order too.
            for table in (Follow, Trigger):
                await db.execute(
                    select(table.id)
                    .where(table.user_id.in_(ids))
                    .order_by(table.id)
                    .with_for_update()
                )
        users = list(
            await db.scalars(select(User).where(involved).order_by(User.id).with_for_update())
        )
        web = next(user for user in users if user.id == web_id)
        owner = next((user for user in users if user.telegram_user_id == telegram_user_id), None)
        result = LinkResult(LinkOutcome.CONNECTED)
        if owner is web:
            result = LinkResult(LinkOutcome.ALREADY_CONNECTED)
        elif owner is not None:
            if await _signs_in(db, owner):
                return LinkResult(LinkOutcome.TAKEN)
            result = await _merge(db, owner, web)
        web.telegram_user_id = telegram_user_id
        web.telegram_chat_id = chat_id
        return result
