import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from test_bot import Chatter, FakeTelegram, Reply

from stakeout_api.app import create_app
from stakeout_contracts import Alert as AlertMessage
from stakeout_delivery.bot import create_dispatcher
from stakeout_delivery.worker import DeliveryLog, TelegramDelivery
from stakeout_shared import telegram_link
from stakeout_shared.auth import mint_token
from stakeout_shared.db import (
    Alert,
    AlertDelivery,
    AuthIdentity,
    CaptureSession,
    Feedback,
    Follow,
    FuserRun,
    Moment,
    PushSubscription,
    Stream,
    TelegramLinkCode,
    Trigger,
    User,
)
from stakeout_shared.settings import Settings
from stakeout_shared.telegram_link import LinkOutcome, create_link_code, link_telegram

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

CONNECTED = "Connected to your Stakeout account."


@pytest.fixture
async def dispatcher(settings: Settings, database: AsyncEngine) -> AsyncIterator[Dispatcher]:
    assert settings.auth.jwt_secret is not None
    async with AsyncClient(base_url="http://unused") as http:
        yield create_dispatcher(database, http, settings.auth.jwt_secret)


@pytest.fixture
def chat(dispatcher: Dispatcher) -> Chatter:
    return Chatter(dispatcher)


async def add(database: AsyncEngine, table: Any, **values: Any) -> uuid.UUID:
    async with database.begin() as conn:
        result = await conn.execute(insert(table).values(**values).returning(table.id))
        return cast(uuid.UUID, result.scalar_one())


async def rows(database: AsyncEngine, *columns: Any) -> list[Any]:
    async with database.connect() as conn:
        return [tuple(row) for row in await conn.execute(select(*columns))]


async def web_user(database: AsyncEngine, email: str = "viewer@example.com") -> uuid.UUID:
    return await add(database, User, email=email)


async def start_link(chat: Chatter, code: str) -> Reply:
    """Opens the link, then presses Connect if the bot offers it."""
    reply = await chat.say(f"/start {code}")
    return await chat.press(reply, "Connect") if "Connect" in reply.buttons else reply


async def open_link(chat: Chatter, database: AsyncEngine, user: uuid.UUID) -> Reply:
    code, _ = await create_link_code(database, user)
    return await start_link(chat, code)


async def new_stream(database: AsyncEngine, key: str = "yt:one") -> uuid.UUID:
    return await add(database, Stream, stream_id=key, platform="youtube", url="x", status="live")


async def new_alert(
    database: AsyncEngine, user: uuid.UUID, stream: uuid.UUID, **values: Any
) -> uuid.UUID:
    values = {
        "kind": "trigger",
        "stream_time": 1,
        "title": "t",
        "decision": {},
        "source_created_at": datetime.now(UTC),
        **values,
    }
    return await add(database, Alert, user_id=user, stream_id=stream, **values)


async def delivered(database: AsyncEngine, user: uuid.UUID, alert: uuid.UUID) -> list[Any]:
    telegram = FakeTelegram()
    delivery = TelegramDelivery(database, Bot("42:TEST", session=telegram), 600)
    message = AlertMessage(
        alert_id=str(alert),
        user_id=str(user),
        stream_id="yt:one",
        kind="trigger",
        stream_time=1,
        created_at=datetime.now(UTC),
    )
    await delivery.on_alert(message)
    return [call.chat_id for call in telegram.calls if isinstance(call, SendMessage)]


async def test_opening_the_link_connects_telegram_and_alerts_reach_the_chat(
    chat: Chatter, database: AsyncEngine
) -> None:
    me = await web_user(database)

    reply = await open_link(chat, database, me)

    assert reply.texts == [CONNECTED]
    assert await rows(database, User.id, User.telegram_user_id, User.telegram_chat_id) == [
        (me, 700, 700)
    ]
    stream = await new_stream(database)
    await add(database, Follow, user_id=me, stream_id=stream)
    alert = await new_alert(database, me, stream)
    assert await delivered(database, me, alert) == [700]


TAKEN = "This Telegram account is connected to another Stakeout account. Disconnect it there first."
EXPIRED = "That link has expired. Open Settings in Stakeout and press Connect Telegram again."


async def test_a_second_link_for_the_same_telegram_says_already_connected(
    chat: Chatter, database: AsyncEngine
) -> None:
    me = await web_user(database)
    await open_link(chat, database, me)

    assert (await open_link(chat, database, me)).texts == ["Already connected."]


async def test_a_new_telegram_replaces_the_old_one(
    dispatcher: Dispatcher, database: AsyncEngine
) -> None:
    me = await web_user(database)
    await open_link(Chatter(dispatcher, 700), database, me)

    reply = await open_link(Chatter(dispatcher, 800), database, me)

    assert reply.texts == [CONNECTED]
    assert await rows(database, User.id, User.telegram_user_id, User.telegram_chat_id) == [
        (me, 800, 800)
    ]


async def test_a_code_works_once(dispatcher: Dispatcher, database: AsyncEngine) -> None:
    me = await web_user(database)
    code, _ = await create_link_code(database, me)
    await start_link(Chatter(dispatcher, 700), code)

    reply = await Chatter(dispatcher, 800).say(f"/start {code}")

    assert reply.texts == [EXPIRED]
    assert await rows(database, User.telegram_user_id) == [(700,)]


@pytest.mark.parametrize("case", ["expired", "unknown"])
async def test_a_stale_or_unknown_code_is_refused(
    chat: Chatter, database: AsyncEngine, case: str
) -> None:
    me = await web_user(database)
    code, _ = await create_link_code(database, me)
    if case == "expired":
        async with database.begin() as conn:
            past = datetime.now(UTC) - timedelta(seconds=1)
            await conn.execute(update(TelegramLinkCode).values(expires_at=past))
    else:
        code = "nothing-like-it"

    assert (await chat.say(f"/start {code}")).texts == [EXPIRED]
    assert await rows(database, User.id, User.telegram_user_id) == [(me, None)]


@pytest.mark.parametrize("sign_in", ["email", "google"])
async def test_a_telegram_owned_by_another_web_account_is_refused(
    chat: Chatter, database: AsyncEngine, sign_in: str
) -> None:
    email = "other@example.com" if sign_in == "email" else None
    theirs = await add(database, User, email=email, telegram_user_id=700, telegram_chat_id=700)
    if sign_in == "google":
        await add(
            database, AuthIdentity, user_id=theirs, provider="google", provider_account_id="g-1"
        )
    me = await web_user(database)

    reply = await open_link(chat, database, me)

    assert reply.texts == [TAKEN]
    owners = dict(await rows(database, User.id, User.telegram_user_id))
    assert owners == {theirs: 700, me: None}


async def telegram_only_user(database: AsyncEngine) -> uuid.UUID:
    return await add(database, User, telegram_user_id=700, telegram_chat_id=700)


async def new_trigger(
    database: AsyncEngine, user: uuid.UUID, stream: uuid.UUID, text: str, status: str = "active"
) -> uuid.UUID:
    return await add(
        database,
        Trigger,
        user_id=user,
        stream_id=stream,
        text=text,
        compiled={"summary": text},
        compiler_version="1",
        kind="one_shot",
        status=status,
    )


async def new_moment(database: AsyncEngine, stream: uuid.UUID) -> uuid.UUID:
    capture = str(uuid.uuid4())
    await add(
        database,
        CaptureSession,
        id=capture,
        stream_id=stream,
        source="server",
        ended_at=datetime.now(UTC),
    )
    run = await add(database, FuserRun, stream_id=stream, capture_id=capture, window_last_seq=1)
    return await add(
        database,
        Moment,
        stream_id=stream,
        stream_time_start=1,
        stream_time_end=2,
        kind="other",
        title="m",
        detail="d",
        evidence=[],
        confidence=1,
        fuser_run_id=run,
    )


async def test_a_telegram_only_user_is_merged_into_the_web_account(
    chat: Chatter, database: AsyncEngine
) -> None:
    old = await telegram_only_user(database)
    me = await web_user(database)
    stream = await new_stream(database)
    await add(database, Follow, user_id=old, stream_id=stream, push=False, auto_alerts=True)
    trigger = await new_trigger(database, old, stream, "a giveaway")
    alert = await new_alert(database, old, stream, trigger_id=trigger)
    await add(database, Feedback, user_id=old, alert_id=alert, rating=1, channel="telegram")
    await add(database, PushSubscription, user_id=old, endpoint="e", p256dh="k", auth="a")

    reply = await open_link(chat, database, me)

    assert reply.texts == ["Connected. 1 stream and 1 alert moved to your account."]
    assert await rows(database, User.id, User.telegram_user_id, User.telegram_chat_id) == [
        (me, 700, 700)
    ]
    assert await rows(database, Follow.user_id, Follow.push, Follow.auto_alerts) == [
        (me, False, True)
    ]
    for table in (Trigger, Alert, Feedback, PushSubscription):
        assert await rows(database, table.user_id) == [(me,)], table
    assert await delivered(database, me, alert) == [700]


async def test_where_both_follow_the_web_settings_win_and_extra_triggers_become_drafts(
    chat: Chatter, database: AsyncEngine
) -> None:
    old = await telegram_only_user(database)
    me = await web_user(database)
    stream, other = await new_stream(database), await new_stream(database, "yt:two")
    await add(database, Follow, user_id=me, stream_id=stream, hype_alerts=False)
    await add(database, Follow, user_id=old, stream_id=stream, hype_alerts=True)
    await add(database, Follow, user_id=old, stream_id=other)
    for n in range(8):
        await new_trigger(database, me, stream, f"mine {n}", "paused" if n % 2 else "active")
    await new_trigger(database, me, stream, "mine draft", "draft")
    for text, status in [
        ("first", "active"),
        ("second", "paused"),
        ("third", "active"),
        ("fourth", "paused"),
        ("done", "fired"),
        ("gone", "deleted"),
    ]:
        await new_trigger(database, old, stream, text, status)
    await new_trigger(database, old, other, "elsewhere")

    reply = await open_link(chat, database, me)

    assert reply.texts == ["Connected. 2 streams and 6 alerts moved to your account."]
    follows = await rows(database, Follow.user_id, Follow.stream_id, Follow.hype_alerts)
    assert sorted(follows) == sorted([(me, stream, False), (me, other, True)])
    moved = {
        text: (user, status)
        for text, user, status in await rows(
            database, Trigger.text, Trigger.user_id, Trigger.status
        )
        if not text.startswith("mine")
    }
    assert moved == {
        "first": (me, "active"),
        "second": (me, "paused"),
        "third": (me, "draft"),
        "fourth": (me, "draft"),
        "done": (me, "fired"),
        "gone": (me, "deleted"),
        "elsewhere": (me, "active"),
    }


async def test_duplicate_alerts_and_votes_keep_the_web_users(
    chat: Chatter, database: AsyncEngine
) -> None:
    old = await telegram_only_user(database)
    me = await web_user(database)
    stream = await new_stream(database)
    shared, only_old = await new_moment(database, stream), await new_moment(database, stream)
    auto = {"kind": "automatic", "moment_id": shared}
    hype = {"kind": "hype", "hype_window_start": 60}
    kept = {
        await new_alert(database, me, stream, **auto),
        await new_alert(database, me, stream, **hype),
    }
    duplicates = [
        await new_alert(database, old, stream, **auto),
        await new_alert(database, old, stream, **hype),
    ]
    for alert in duplicates:
        await add(
            database, AlertDelivery, alert_id=alert, channel="telegram", target="700", status="sent"
        )
        await add(database, Feedback, user_id=old, alert_id=alert, rating=1, channel="telegram")
    kept |= {
        await new_alert(database, old, stream, kind="automatic", moment_id=only_old),
        await new_alert(database, old, stream, kind="hype", hype_window_start=120),
    }
    for user, moment, rating in [(me, shared, -1), (old, shared, 1), (old, only_old, 1)]:
        await add(database, Feedback, user_id=user, moment_id=moment, rating=rating, channel="web")

    await open_link(chat, database, me)

    assert {r for (r,) in await rows(database, Alert.id)} == kept
    assert set(await rows(database, Alert.user_id)) == {(me,)}
    assert {r for (r,) in await rows(database, AlertDelivery.alert_id)} <= kept
    assert len(await rows(database, AlertDelivery.id)) == 2
    votes = await rows(database, Feedback.user_id, Feedback.moment_id, Feedback.rating)
    assert sorted(votes) == sorted([(me, shared, -1), (me, only_old, 1)])


async def test_a_telegram_user_with_nothing_is_merged_too(
    chat: Chatter, database: AsyncEngine
) -> None:
    await chat.say("/start")
    me = await web_user(database)

    reply = await open_link(chat, database, me)

    assert reply.texts == ["Connected. 0 streams and 0 alerts moved to your account."]
    assert await rows(database, User.id, User.telegram_user_id) == [(me, 700)]


async def test_disconnect_stops_alerts_and_the_chat_starts_afresh(
    chat: Chatter, database: AsyncEngine, settings: Settings
) -> None:
    me = await web_user(database)
    await open_link(chat, database, me)
    stream = await new_stream(database)
    await add(database, Follow, user_id=me, stream_id=stream)
    assert settings.auth.jwt_secret is not None
    token = mint_token(settings.auth.jwt_secret, me, timedelta(minutes=5))
    app = create_app(settings)

    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http,
    ):
        await http.delete("/v1/telegram", headers={"Authorization": f"Bearer {token}"})

    assert await delivered(database, me, await new_alert(database, me, stream)) == []
    await chat.say("/start")
    users = dict(await rows(database, User.id, User.telegram_user_id))
    assert users.pop(me) is None
    assert list(users.values()) == [700]


async def test_opening_the_link_changes_nothing_until_connect_is_pressed(
    chat: Chatter, database: AsyncEngine
) -> None:
    old = await telegram_only_user(database)
    me = await web_user(database)
    stream = await new_stream(database)
    await add(database, Follow, user_id=old, stream_id=stream)
    await new_trigger(database, old, stream, "a giveaway")
    code, _ = await create_link_code(database, me)

    reply = await chat.say(f"/start {code}")

    assert reply.texts == [
        "Connect this chat to the Stakeout account viewer@example.com? Your 1 stream and 1 alert "
        "will move to it, and this can't be undone. Only press Connect if that account is yours."
    ]
    assert list(reply.buttons) == ["Connect"]
    assert await rows(database, Follow.user_id) == [(old,)]
    assert await rows(database, Trigger.user_id) == [(old,)]
    assert await rows(database, TelegramLinkCode.used_at) == [(None,)]


async def test_a_telegram_with_no_account_is_asked_before_it_is_connected(
    chat: Chatter, database: AsyncEngine
) -> None:
    me = await web_user(database)
    code, _ = await create_link_code(database, me)

    reply = await chat.say(f"/start {code}")

    assert reply.texts == [
        "Connect this chat to the Stakeout account viewer@example.com? Its alerts will come here. "
        "Only press Connect if that account is yours."
    ]
    assert await rows(database, User.telegram_user_id) == [(None,)]


async def test_a_redelivered_start_or_press_after_connecting_says_already_connected(
    chat: Chatter, database: AsyncEngine
) -> None:
    me = await web_user(database)
    code, _ = await create_link_code(database, me)
    offer = await chat.say(f"/start {code}")
    await chat.press(offer, "Connect")

    assert (await chat.say(f"/start {code}")).texts == ["Already connected."]
    assert (await chat.press(offer, "Connect")).texts == ["Already connected."]


async def test_opening_a_link_again_restores_a_lost_chat(
    chat: Chatter, database: AsyncEngine
) -> None:
    me = await web_user(database)
    await open_link(chat, database, me)
    async with database.begin() as conn:
        await conn.execute(update(User).values(telegram_chat_id=None))

    await open_link(chat, database, me)

    assert await rows(database, User.telegram_chat_id) == [(700,)]


async def test_the_second_to_press_connect_on_one_code_is_refused(
    dispatcher: Dispatcher, database: AsyncEngine
) -> None:
    me = await web_user(database)
    code, _ = await create_link_code(database, me)
    first, second = Chatter(dispatcher, 700), Chatter(dispatcher, 800)
    offers = [await first.say(f"/start {code}"), await second.say(f"/start {code}")]
    await first.press(offers[0], "Connect")

    assert (await second.press(offers[1], "Connect")).texts == [EXPIRED]
    assert await rows(database, User.telegram_user_id) == [(700,)]


@pytest.mark.parametrize("holds", [Follow, Trigger])
async def test_a_merge_waits_for_an_alert_being_written(
    database: AsyncEngine, holds: type[Follow] | type[Trigger]
) -> None:
    old = await telegram_only_user(database)
    me = await web_user(database)
    stream = await new_stream(database)
    await add(database, Follow, user_id=old, stream_id=stream)
    await new_trigger(database, old, stream, "a giveaway")
    code, _ = await create_link_code(database, me)

    async with database.connect() as writer, writer.begin():
        await writer.execute(select(holds.id).where(holds.user_id == old).with_for_update())
        merge = asyncio.create_task(link_telegram(database, code, 700, 700))
        await asyncio.sleep(0.5)
        await writer.execute(
            insert(Alert).values(
                user_id=old,
                stream_id=stream,
                kind="trigger",
                stream_time=1,
                title="t",
                decision={},
                source_created_at=datetime.now(UTC),
            )
        )

    assert (await merge).outcome is LinkOutcome.MERGED
    assert await rows(database, Alert.user_id) == [(me,)]


async def test_a_merge_that_loses_a_race_is_tried_again(
    database: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await telegram_only_user(database)
    me = await web_user(database)
    code, _ = await create_link_code(database, me)
    real = telegram_link._merge
    calls = 0

    async def deadlocked_once(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            error = Exception("deadlock detected")
            error.sqlstate = "40P01"  # type: ignore[attr-defined]
            raise OperationalError("SELECT", None, error)
        return await real(*args)

    monkeypatch.setattr(telegram_link, "_merge", deadlocked_once)

    assert (await link_telegram(database, code, 700, 700)).outcome is LinkOutcome.MERGED
    assert await rows(database, User.id) == [(me,)]


async def test_a_failed_connect_says_so_and_can_be_pressed_again(
    chat: Chatter, database: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await telegram_only_user(database)
    me = await web_user(database)
    code, _ = await create_link_code(database, me)
    offer = await chat.say(f"/start {code}")

    async def broken(*args: Any) -> Any:
        raise OperationalError("SELECT", None, Exception("gone"))

    with monkeypatch.context() as patch:
        patch.setattr(telegram_link, "_merge", broken)
        failed = await chat.press(offer, "Connect")

    assert failed.texts == ["That didn't work. Press Connect again."]
    assert (await chat.press(offer, "Connect")).text.startswith("Connected.")


async def test_an_alert_read_before_a_merge_is_still_wanted(database: AsyncEngine) -> None:
    old = await telegram_only_user(database)
    me = await web_user(database)
    stream = await new_stream(database)
    await add(database, Follow, user_id=old, stream_id=stream)
    alert = await new_alert(database, old, stream)
    async with AsyncSession(database, expire_on_commit=False) as db:
        read_before = await db.get_one(Alert, alert)
    code, _ = await create_link_code(database, me)

    await link_telegram(database, code, 700, 700)

    assert await DeliveryLog(database, "telegram").wanted(read_before)


@pytest.mark.parametrize(("status", "sent"), [("sent", []), ("skipped", [700])])
async def test_a_merge_does_not_send_a_delivered_alert_again(
    chat: Chatter, database: AsyncEngine, status: str, sent: list[int]
) -> None:
    old = await telegram_only_user(database)
    me = await web_user(database)
    stream = await new_stream(database)
    await add(database, Follow, user_id=me, stream_id=stream)
    hype = {"kind": "hype", "hype_window_start": 60}
    queued = await new_alert(database, me, stream, **hype)
    theirs = await new_alert(database, old, stream, **hype)
    await add(
        database, AlertDelivery, alert_id=theirs, channel="telegram", target="700", status=status
    )

    await open_link(chat, database, me)

    assert await delivered(database, me, queued) == sent
