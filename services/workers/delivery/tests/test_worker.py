import asyncio
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import SendMessage, TelegramMethod
from redis.asyncio import Redis
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import Alert
from stakeout_delivery.worker import (
    TELEGRAM_GROUP,
    StillSending,
    TelegramDelivery,
    consume_telegram,
)
from stakeout_shared.bus import ALERTS, publish
from stakeout_shared.db import Alert as AlertRow
from stakeout_shared.db import AlertDelivery, Follow, Stream, Trigger, User
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_testing.support import wait_until

pytestmark = pytest.mark.integration

CHAT_ID = 700
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


class FakeTelegram(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[SendMessage] = []
        self.failures: list[Any] = []
        self.hang = False

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,  # noqa: ASYNC109
    ) -> Any:
        assert isinstance(method, SendMessage)
        self.sent.append(method)
        if self.hang:
            await asyncio.Event().wait()
        if self.failures:
            raise self.failures.pop(0)(method)
        return True

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,  # noqa: ASYNC109
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        yield b""

    async def close(self) -> None:
        pass


@pytest.fixture
def telegram() -> FakeTelegram:
    return FakeTelegram()


@pytest.fixture
def delivery(database: AsyncEngine, telegram: FakeTelegram) -> TelegramDelivery:
    return TelegramDelivery(database, Bot("42:TEST", session=telegram), 600, now=lambda: NOW)


async def seed(
    database: AsyncEngine, *, chat_id: int | None = CHAT_ID, age_s: float = 15, **values: Any
) -> Alert:
    async with database.begin() as conn:
        user = (
            await conn.execute(insert(User).values(telegram_chat_id=chat_id).returning(User.id))
        ).scalar_one()
        stream = (
            await conn.execute(
                insert(Stream)
                .values(stream_id=f"yt:{user}", platform="youtube", url="x", status="live")
                .returning(Stream.id)
            )
        ).scalar_one()
        await conn.execute(insert(Follow).values(user_id=user, stream_id=stream))
        row = {
            "user_id": user,
            "stream_id": stream,
            "kind": "trigger",
            "stream_time": 3733.4,
            "title": "Price announced",
            "context": "They named the price",
            "quote": "it's 499",
            "deep_link": "https://www.youtube.com/watch?v=abc&t=3703s",
            "decision": {},
            "source_created_at": NOW - timedelta(seconds=age_s),
        } | values
        alert_id = (
            await conn.execute(insert(AlertRow).values(**row).returning(AlertRow.id))
        ).scalar_one()
    return Alert(
        alert_id=str(alert_id),
        user_id=str(user),
        stream_id=f"yt:{user}",
        kind=row["kind"],
        stream_time=row["stream_time"],
        created_at=NOW,
    )


async def deliveries(database: AsyncEngine) -> list[tuple[str, ...]]:
    async with database.connect() as conn:
        rows = await conn.execute(
            select(AlertDelivery.channel, AlertDelivery.target, AlertDelivery.status)
        )
        return [tuple(row) for row in rows]


async def statuses(database: AsyncEngine) -> list[str]:
    return [status for _, _, status in await deliveries(database)]


async def age_the_claim(database: AsyncEngine) -> None:
    async with database.begin() as conn:
        await conn.execute(
            update(AlertDelivery).values(created_at=datetime.now(UTC) - timedelta(seconds=61))
        )


async def test_an_alert_is_sent_once_with_its_link_and_vote_buttons(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    alert = await seed(database)

    await delivery.on_alert(alert)
    await delivery.on_alert(alert)

    [message] = telegram.sent
    assert message.chat_id == CHAT_ID
    assert message.text == (
        "Price announced\n"
        "They named the price\n"
        "“it's 499”\n"
        "at 1:02:13 · 15 s ago\n"
        "https://www.youtube.com/watch?v=abc&t=3703s"
    )
    [row] = message.reply_markup.inline_keyboard  # type: ignore[union-attr]
    assert [(b.text, b.callback_data) for b in row] == [
        ("👍", f"fb:{alert.alert_id}:up"),
        ("👎", f"fb:{alert.alert_id}:down"),
    ]
    assert await deliveries(database) == [("telegram", str(CHAT_ID), "sent")]


@pytest.mark.parametrize("kind", ["automatic", "hype", "something-new"])
async def test_every_kind_is_sent_even_with_only_a_title(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine, kind: str
) -> None:
    alert = await seed(
        database,
        kind=kind,
        context=None,
        quote=None,
        deep_link=None,
        stream_time=65,
        age_s=150,
    )

    await delivery.on_alert(alert)

    assert [m.text for m in telegram.sent] == ["Price announced\nat 0:01:05 · 2 min ago"]


async def test_a_stale_alert_is_recorded_as_skipped_and_not_sent(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    alert = await seed(database, age_s=601)

    await delivery.on_alert(alert)
    await delivery.on_alert(alert)

    assert telegram.sent == []
    assert await statuses(database) == ["skipped"]


async def test_a_telegram_channel_that_is_off_is_skipped_for_good(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    alert = await seed(database)
    async with database.begin() as conn:
        await conn.execute(update(Follow).values(telegram=False))

    await delivery.on_alert(alert)
    async with database.begin() as conn:
        await conn.execute(update(Follow).values(telegram=True))
    await delivery.on_alert(alert)

    assert telegram.sent == []
    assert await deliveries(database) == [("telegram", str(CHAT_ID), "skipped")]


async def test_turning_off_push_or_another_stream_does_not_stop_telegram(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    alert = await seed(database)
    async with database.begin() as conn:
        await conn.execute(update(Follow).values(push=False))
        user = uuid.UUID(alert.user_id)
        other = await conn.scalar(
            insert(Stream)
            .values(stream_id="yt:other", platform="youtube", url="x", status="live")
            .returning(Stream.id)
        )
        await conn.execute(
            insert(Follow).values(user_id=user, stream_id=other, push=False, telegram=False)
        )

    await delivery.on_alert(alert)

    assert await statuses(database) == ["sent"]


async def test_an_alert_for_an_unfollowed_stream_is_skipped(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    alert = await seed(database)
    async with database.begin() as conn:
        await conn.execute(delete(Follow))

    await delivery.on_alert(alert)

    assert telegram.sent == []
    assert await statuses(database) == ["skipped"]


async def test_a_channel_turned_off_during_a_429_wait_is_honoured(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    alert = await seed(database)
    telegram.failures = [lambda m: TelegramRetryAfter(m, "Too Many Requests", retry_after=1)]

    sending = asyncio.create_task(delivery.on_alert(alert))
    await wait_until(lambda: len(telegram.sent) == 1)
    async with database.begin() as conn:
        await conn.execute(update(Follow).values(telegram=False))
    await sending

    assert len(telegram.sent) == 1
    assert await statuses(database) == ["skipped"]


async def test_an_alert_with_nowhere_to_go_is_dropped(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    alert = await seed(database, chat_id=None)

    await delivery.on_alert(alert)
    await delivery.on_alert(alert.model_copy(update={"alert_id": str(uuid.uuid4())}))

    assert telegram.sent == []
    assert await deliveries(database) == []


async def test_a_429_is_waited_out_before_the_send_is_claimed_again(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    alert = await seed(database)
    telegram.failures = [lambda m: TelegramRetryAfter(m, "Too Many Requests", retry_after=1)]
    started = asyncio.get_running_loop().time()

    sending = asyncio.create_task(delivery.on_alert(alert))
    await wait_until(lambda: len(telegram.sent) == 1)
    await asyncio.sleep(0.3)
    assert await deliveries(database) == []
    await sending

    assert asyncio.get_running_loop().time() - started >= 1
    assert len(telegram.sent) == 2
    assert await statuses(database) == ["sent"]


async def test_a_blocked_bot_fails_the_delivery_and_forgets_the_chat(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    alert = await seed(database)
    telegram.failures = [lambda m: TelegramForbiddenError(m, "bot was blocked by the user")]

    await delivery.on_alert(alert)

    assert await statuses(database) == ["failed"]
    async with database.connect() as conn:
        assert await conn.scalar(select(User.telegram_chat_id)) is None


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (TelegramBadRequest, "failed"),
        (TelegramNetworkError, "unknown"),
        (TelegramServerError, "unknown"),
    ],
)
async def test_an_errored_send_is_never_repeated(
    delivery: TelegramDelivery,
    telegram: FakeTelegram,
    database: AsyncEngine,
    error: Any,
    status: str,
) -> None:
    alert = await seed(database)
    telegram.failures = [lambda m: error(m, "boom")]

    await delivery.on_alert(alert)
    await delivery.on_alert(alert)

    assert len(telegram.sent) == 1
    assert await statuses(database) == [status]


async def new_trigger(database: AsyncEngine, alert: Alert) -> uuid.UUID:
    async with database.begin() as conn:
        stream = await conn.scalar(
            select(AlertRow.stream_id).where(AlertRow.id == uuid.UUID(alert.alert_id))
        )
        statement = insert(Trigger).values(
            user_id=uuid.UUID(alert.user_id),
            stream_id=stream,
            text="price",
            compiled={},
            compiler_version="1",
            kind="repeating",
            status="active",
        )
        return (await conn.execute(statement.returning(Trigger.id))).scalar_one()


async def history(
    database: AsyncEngine, alert: Alert, trigger: uuid.UUID, *quiet: bool
) -> list[Alert]:
    """More alerts like `alert` from one trigger, oldest first."""
    async with database.begin() as conn:
        row = dict((await conn.execute(select(AlertRow.__table__).limit(1))).mappings().one())
        count = await conn.scalar(select(func.count()).select_from(AlertRow)) or 0
        stored = []
        for number, is_quiet in enumerate(quiet, start=count + 1):
            # Ids made in one millisecond don't sort by age, so these are set by hand.
            key = uuid.UUID(int=(1 << 127) + number)
            await conn.execute(
                insert(AlertRow).values(row | {"id": key, "trigger_id": trigger, "quiet": is_quiet})
            )
            stored.append(alert.model_copy(update={"alert_id": str(key)}))
    return stored


async def test_a_quiet_alert_is_recorded_as_skipped_and_not_sent(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    alert = await seed(database, quiet=True)

    await delivery.on_alert(alert)
    await delivery.on_alert(alert)

    assert telegram.sent == []
    assert await deliveries(database) == [("telegram", str(CHAT_ID), "skipped")]


def time_line(message: SendMessage) -> str:
    return message.text.split("\n")[-2]


async def test_the_next_alert_from_a_trigger_counts_the_quiet_ones_since_the_last_loud_one(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    first = await seed(database)
    trigger = await new_trigger(database, first)
    other = await new_trigger(database, first)
    await history(database, first, trigger, True, False, True)
    await history(database, first, other, True)
    [_, loud, _] = await history(database, first, trigger, True, False, True)

    await delivery.on_alert(loud)

    [message] = telegram.sent
    assert time_line(message) == "at 1:02:13 · 15 s ago · 2 more in the app"


async def test_an_alert_with_no_quiet_ones_before_it_says_nothing_more(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    first = await seed(database)
    trigger = await new_trigger(database, first)
    await history(database, first, trigger, True, False)
    [next_loud, _] = await history(database, first, trigger, False, True)

    await delivery.on_alert(next_loud)

    assert [time_line(m) for m in telegram.sent] == ["at 1:02:13 · 15 s ago"]


async def test_an_alert_without_a_trigger_never_counts_quiet_ones(
    delivery: TelegramDelivery, telegram: FakeTelegram, database: AsyncEngine
) -> None:
    await seed(database, kind="hype", quiet=True, hype_window_start=1)
    async with database.begin() as conn:
        row = dict((await conn.execute(select(AlertRow.__table__))).mappings().one())
        key = uuid.UUID(int=1 << 127)
        await conn.execute(
            insert(AlertRow).values(row | {"id": key, "quiet": False, "hype_window_start": 2})
        )
    alert = Alert(
        alert_id=str(key),
        user_id=str(row["user_id"]),
        stream_id="yt:x",
        kind="hype",
        stream_time=1,
        created_at=NOW,
    )

    await delivery.on_alert(alert)

    assert [time_line(m) for m in telegram.sent] == ["at 1:02:13 · 15 s ago"]


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


async def pending(redis: Redis) -> int:
    return int((await redis.xpending(ALERTS, TELEGRAM_GROUP))["pending"])


async def test_a_crash_between_sending_and_sent_never_sends_twice(
    delivery: TelegramDelivery,
    telegram: FakeTelegram,
    database: AsyncEngine,
    redis: Redis,
    settings: Settings,
) -> None:
    settings.bus.claim_idle_seconds = 0.1
    settings.bus.max_deliveries = 100
    alert = await seed(database)
    await publish(redis, ALERTS, "Alert", alert.alert_id, alert, settings.bus)

    telegram.hang = True
    crashed = asyncio.create_task(
        consume_telegram(redis, delivery, settings, asyncio.Event(), "one")
    )
    await wait_until(lambda: len(telegram.sent) == 1)
    crashed.cancel()
    await asyncio.gather(crashed, return_exceptions=True)
    assert await statuses(database) == ["sending"]
    telegram.hang = False

    with pytest.raises(StillSending):
        await delivery.on_alert(alert)

    stop = asyncio.Event()
    restarted = asyncio.create_task(consume_telegram(redis, delivery, settings, stop, "two"))
    await asyncio.sleep(0.5)
    assert (await pending(redis), await statuses(database)) == (1, ["sending"])

    await age_the_claim(database)
    async with asyncio.timeout(5):
        while await pending(redis):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    stop.set()
    await restarted

    assert len(telegram.sent) == 1
    assert await statuses(database) == ["unknown"]
