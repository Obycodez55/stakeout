import asyncio
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import structlog
from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from redis.asyncio import Redis
from sqlalchemy import and_, delete, func, select, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import Alert
from stakeout_shared.bus import ALERTS, consume
from stakeout_shared.db import (
    ALERT_TRIGGER,
    CHANNEL_PUSH,
    CHANNEL_TELEGRAM,
    DELIVERY_FAILED,
    DELIVERY_SENDING,
    DELIVERY_SENT,
    DELIVERY_SKIPPED,
    DELIVERY_UNKNOWN,
    AlertDelivery,
    Follow,
    User,
)
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.settings import Settings

TELEGRAM_GROUP = "delivery-telegram"
CONCURRENT_CHATS = 8
# A send this old has no live sender left, and whether Telegram got it can't be known.
ABANDONED_AFTER = timedelta(seconds=60)
CHANNEL_SWITCHES = {CHANNEL_TELEGRAM: Follow.telegram, CHANNEL_PUSH: Follow.push}

log = structlog.get_logger("stakeout.delivery.worker")


class StillSending(Exception):
    pass


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds} s ago" if seconds < 60 else f"{seconds // 60} min ago"


def _clock(stream_time: float) -> str:
    minutes, seconds = divmod(int(stream_time), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}"


def _text(alert: AlertRow, now: datetime, more: int) -> str:
    lines = [alert.title, *message_lines(alert, now, more), alert.deep_link]
    return "\n".join(line for line in lines if line)


def _vote_buttons(alert_id: uuid.UUID) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=label, callback_data=f"fb:{alert_id}:{vote}")
                for label, vote in (("👍", "up"), ("👎", "down"))
            ]
        ]
    )


def skip_event(alert: AlertRow, stale: bool) -> str:
    if alert.quiet:
        return "delivery.skipped_quiet"
    return "delivery.skipped_stale" if stale else "delivery.skipped_off"


class DeliveryLog:
    """One row per alert, channel and target, so a target is sent to at most once."""

    def __init__(self, engine: AsyncEngine, channel: str) -> None:
        self.engine = engine
        self.channel = channel

    async def wanted(self, alert: AlertRow) -> bool:
        """False when the channel is off for this stream, or it has been unfollowed."""
        # Joined from the stored alert: an account merge can move it after it was read.
        same_follow = and_(
            AlertRow.user_id == Follow.user_id, AlertRow.stream_id == Follow.stream_id
        )
        async with self.engine.connect() as conn:
            switch = await conn.scalar(
                select(CHANNEL_SWITCHES[self.channel])
                .join(AlertRow, same_follow)
                .where(AlertRow.id == alert.id)
            )
        return bool(switch)

    async def quiet_before(self, alert: AlertRow) -> int:
        """Quiet alerts from this one's trigger since the last one that notified."""
        if alert.kind != ALERT_TRIGGER:
            return 0
        # Only older ids are counted, so a redelivery gets the same number.
        earlier = and_(
            AlertRow.user_id == alert.user_id,
            AlertRow.trigger_id == alert.trigger_id,
            AlertRow.id < alert.id,
        )
        last_loud = (
            select(AlertRow.id)
            .where(earlier, ~AlertRow.quiet)
            .order_by(AlertRow.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        async with self.engine.connect() as conn:
            count = await conn.scalar(
                select(func.count())
                .select_from(AlertRow)
                .where(earlier, AlertRow.quiet, func.coalesce(AlertRow.id > last_loud, true()))
            )
        return count or 0

    async def claim(self, alert_id: uuid.UUID, target: str, status: str) -> uuid.UUID | None:
        statement = (
            insert(AlertDelivery)
            .values(alert_id=alert_id, channel=self.channel, target=target, status=status)
            .on_conflict_do_nothing()
            .returning(AlertDelivery.id)
        )
        async with self.engine.begin() as conn:
            return await conn.scalar(statement)

    async def release(self, claim: uuid.UUID) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(delete(AlertDelivery).where(AlertDelivery.id == claim))

    async def settle_earlier(self, alert_id: uuid.UUID, target: str) -> None:
        sending = (
            AlertDelivery.alert_id == alert_id,
            AlertDelivery.channel == self.channel,
            AlertDelivery.target == target,
            AlertDelivery.status == DELIVERY_SENDING,
        )
        async with self.engine.begin() as conn:
            await conn.execute(
                update(AlertDelivery)
                .where(*sending, AlertDelivery.created_at < func.now() - ABANDONED_AFTER)
                .values(status=DELIVERY_UNKNOWN)
            )
            if await conn.scalar(select(AlertDelivery.id).where(*sending)) is not None:
                raise StillSending(f"alert {alert_id} is being sent")

    async def finish(self, claim: uuid.UUID, status: str, error: str | None = None) -> None:
        sent_at = func.now() if status == DELIVERY_SENT else None
        async with self.engine.begin() as conn:
            await conn.execute(
                update(AlertDelivery)
                .where(AlertDelivery.id == claim)
                .values(status=status, error=error, sent_at=sent_at)
            )
        log.info("delivery.finished", delivery_id=str(claim), status=status, error=error)


def message_lines(alert: AlertRow, now: datetime, more: int) -> list[str]:
    age = (now - alert.source_created_at).total_seconds()
    when = f"at {_clock(alert.stream_time)} · {_ago(age)}"
    if more:
        when += f" · {more} more in the app"
    quote = f"“{alert.quote}”" if alert.quote else None
    return [line for line in (alert.context, quote, when) if line]


class TelegramDelivery:
    def __init__(
        self,
        engine: AsyncEngine,
        bot: Bot,
        max_alert_age_s: float,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.engine = engine
        self.log = DeliveryLog(engine, CHANNEL_TELEGRAM)
        self.bot = bot
        self.max_alert_age_s = max_alert_age_s
        self.now = now
        self.not_before: dict[int, float] = {}

    async def on_alert(self, message: Alert) -> None:
        async with AsyncSession(self.engine) as db:
            row = (
                await db.execute(
                    select(AlertRow, User.telegram_chat_id)
                    .join(User, User.id == AlertRow.user_id)
                    .where(AlertRow.id == uuid.UUID(message.alert_id))
                )
            ).first()
        if row is None:
            return
        alert, chat_id = row
        if chat_id is None:
            return
        more = await self.log.quiet_before(alert)
        while True:
            await asyncio.sleep(self.not_before.get(chat_id, 0) - time.monotonic())
            now = self.now()
            stale = (now - alert.source_created_at).total_seconds() > self.max_alert_age_s
            skip = alert.quiet or stale or not await self.log.wanted(alert)
            claim = await self.log.claim(
                alert.id, str(chat_id), DELIVERY_SKIPPED if skip else DELIVERY_SENDING
            )
            if claim is None:
                await self.log.settle_earlier(alert.id, str(chat_id))
                return
            if skip:
                log.info(skip_event(alert, stale), alert_id=message.alert_id)
                return
            try:
                await self.bot.send_message(
                    chat_id, _text(alert, now, more), reply_markup=_vote_buttons(alert.id)
                )
            except TelegramRetryAfter as exc:
                # Telegram refused it, so the claim goes and the wait happens unclaimed.
                await self.log.release(claim)
                self.not_before[chat_id] = time.monotonic() + exc.retry_after
                continue
            except TelegramForbiddenError as exc:
                await self.log.finish(claim, DELIVERY_FAILED, exc.message)
                async with self.engine.begin() as conn:
                    await conn.execute(
                        update(User)
                        .where(User.telegram_chat_id == chat_id)
                        .values(telegram_chat_id=None)
                    )
            except (TelegramNetworkError, TelegramServerError) as exc:
                # A network error's message can hold the request URL, which holds the bot token.
                await self.log.finish(claim, DELIVERY_UNKNOWN, type(exc).__name__)
            except TelegramAPIError as exc:
                await self.log.finish(claim, DELIVERY_FAILED, exc.message)
            else:
                await self.log.finish(claim, DELIVERY_SENT)
            return


async def consume_telegram(
    redis: Redis, delivery: TelegramDelivery, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await consume(
        redis,
        stage=TELEGRAM_GROUP,
        stream=ALERTS,
        group=TELEGRAM_GROUP,
        consumer=consumer,
        model=Alert,
        handler=delivery.on_alert,
        bus=settings.bus,
        stop=stop,
        key=lambda alert: alert.user_id,
        max_in_flight=CONCURRENT_CHATS,
    )
