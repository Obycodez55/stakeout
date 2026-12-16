import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine
from test_bot import Chatter, FakeTelegram, Reply

from stakeout_api.app import create_app
from stakeout_contracts import Alert as AlertMessage
from stakeout_delivery.bot import create_dispatcher
from stakeout_delivery.worker import TelegramDelivery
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
from stakeout_shared.telegram_link import create_link_code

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


async def open_link(chat: Chatter, database: AsyncEngine, user: uuid.UUID) -> Reply:
    code, _ = await create_link_code(database, user)
    return await chat.say(f"/start {code}")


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
    await Chatter(dispatcher, 700).say(f"/start {code}")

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
    assert await rows(database, AlertDelivery.id) == []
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
