import itertools
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime
from functools import partial
from typing import Any

import jwt
import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage, TelegramMethod
from aiogram.types import CallbackQuery, Chat, InlineKeyboardMarkup, Message, Update, User
from httpx import ASGITransport, AsyncClient, Request
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_api.app import create_app
from stakeout_delivery.bot import create_dispatcher
from stakeout_shared.compiler import CompiledTrigger
from stakeout_shared.db import Alert, Feedback, Follow, Stream, Trigger
from stakeout_shared.db import User as Account
from stakeout_shared.platforms import resolve
from stakeout_shared.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database")]

VIDEOS = {
    "4t4AQ15yj1M": "lofi radio",
    "jfKfPfyJRdk": "launch day",
}


def fetch_video(url: str) -> dict[str, Any]:
    video = next(v for v in VIDEOS if v in url)
    return {"id": video, "live_status": "is_live", "title": VIDEOS[video]}


async def compile_stub(
    text: str, *, title: str | None = None, stream_id: uuid.UUID
) -> CompiledTrigger:
    if "slide" in text:
        return CompiledTrigger(status="unsupported", reason="That needs vision.")
    return CompiledTrigger(
        status="ok",
        summary=f"Summary of {text}",
        keywords=["giveaway", "raffle"],
        verifier_question="Is a giveaway announced?",
        kind="repeating",
        cooldown_s=600,
    )


class FakeTelegram(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,  # noqa: ASYNC109
    ) -> Any:
        self.calls.append(method)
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


class Chatter:
    def __init__(self, dispatcher: Dispatcher, user_id: int = 700) -> None:
        self.telegram = FakeTelegram()
        self.bot = Bot("42:TEST", session=self.telegram)
        self.dispatcher = dispatcher
        self.user = User(id=user_id, is_bot=False, first_name="Ada")
        self.chat = Chat(id=user_id, type="private")
        self.ids = itertools.count(1)

    def _message(self, text: str) -> Message:
        return Message(
            message_id=next(self.ids),
            date=datetime.now(UTC),
            chat=self.chat,
            from_user=self.user,
            text=text,
        )

    async def _feed(self, **update: Any) -> list[TelegramMethod[Any]]:
        before = len(self.telegram.calls)
        await self.dispatcher.feed_update(self.bot, Update(update_id=next(self.ids), **update))
        return self.telegram.calls[before:]

    async def say(self, text: str) -> "Reply":
        return Reply(await self._feed(message=self._message(text)))

    async def press(self, reply: "Reply", label: str) -> "Reply":
        return await self.tap(reply.buttons[label])

    async def tap(self, data: str) -> "Reply":
        query = CallbackQuery(
            id=str(next(self.ids)),
            from_user=self.user,
            chat_instance="c",
            data=data,
            message=self._message("shown"),
        )
        return Reply(await self._feed(callback_query=query))


class Reply:
    def __init__(self, calls: list[TelegramMethod[Any]]) -> None:
        shown = [c for c in calls if isinstance(c, SendMessage | EditMessageText)]
        self.texts = [str(c.text) for c in shown]
        self.toasts = [c.text for c in calls if isinstance(c, AnswerCallbackQuery)]
        self.text = "\n".join(self.texts)
        self.buttons: dict[str, str] = {}
        for call in shown:
            markup = call.reply_markup
            if isinstance(markup, InlineKeyboardMarkup):
                for button in itertools.chain.from_iterable(markup.inline_keyboard):
                    assert button.callback_data is not None
                    assert len(button.callback_data.encode()) <= 64
                    self.buttons.setdefault(button.text, button.callback_data)


@pytest.fixture
def sent() -> list[Request]:
    return []


@pytest.fixture
async def dispatcher(
    settings: Settings, database: AsyncEngine, sent: list[Request]
) -> AsyncIterator[Dispatcher]:
    app = create_app(settings, resolve=partial(resolve, fetch=fetch_video), compile=compile_stub)

    async def record(request: Request) -> None:
        sent.append(request)

    assert settings.auth.jwt_secret is not None
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            event_hooks={"request": [record]},
        ) as http,
    ):
        yield create_dispatcher(database, http, settings.auth.jwt_secret)


@pytest.fixture
def chat(dispatcher: Dispatcher) -> Chatter:
    return Chatter(dispatcher)


async def column(database: AsyncEngine, *columns: Any) -> list[Any]:
    async with database.connect() as conn:
        return [tuple(row) for row in await conn.execute(select(*columns))]


async def test_start_creates_the_user_once_and_keeps_the_chat(
    chat: Chatter, database: AsyncEngine, sent: list[Request]
) -> None:
    await chat.say("/start")
    reply = await chat.say("/start")

    assert "/follow" in reply.text
    assert await column(database, Account.telegram_user_id, Account.telegram_chat_id) == [
        (700, 700)
    ]
    assert sent == []


async def test_a_new_user_follows_a_stream_and_saves_a_trigger(
    chat: Chatter, database: AsyncEngine
) -> None:
    await chat.say("/start")

    followed = await chat.say("/follow https://youtu.be/4t4AQ15yj1M")
    assert "lofi radio" in followed.text

    draft = await chat.say("/alert when they announce a giveaway")
    assert "Summary of when they announce a giveaway" in draft.text
    assert "giveaway, raffle" in draft.text
    assert "Alerts: every time something new happens" in draft.text
    assert await column(database, Trigger.status) == [("draft",)]

    saved = await chat.press(draft, "Save")
    assert "Saved" in saved.text
    assert await column(database, Trigger.status) == [("active",)]


LOFI = "/follow https://youtu.be/4t4AQ15yj1M"
LAUNCH = "/follow https://youtu.be/jfKfPfyJRdk"


@pytest.fixture
async def following(chat: Chatter) -> Chatter:
    await chat.say("/start")
    await chat.say(LOFI)
    return chat


async def saved_trigger(chat: Chatter, text: str = "a giveaway") -> None:
    await chat.press(await chat.say(f"/alert {text}"), "Save")


@pytest.mark.parametrize(
    ("command", "hint"),
    [
        ("/follow", "/follow"),
        ("/alert", "/alert"),
        ("/alert a giveaway", "/follow"),
        ("/triggers", "/follow"),
        ("/unfollow", "/follow"),
        ("/settings", "/follow"),
    ],
)
async def test_a_command_with_nothing_to_work_on_says_what_to_do(
    chat: Chatter, command: str, hint: str
) -> None:
    await chat.say("/start")

    assert hint in (await chat.say(command)).text


async def test_a_command_before_start_asks_for_it(chat: Chatter, sent: list[Request]) -> None:
    reply = await chat.say("/triggers")

    assert "/start" in reply.text
    assert sent == []


async def test_the_apis_refusal_is_shown(following: Chatter) -> None:
    assert (await following.say("/alert when they show the slide")).text == "That needs vision."
    assert "link isn't" in (await following.say("/follow https://example.com/x")).text


async def test_group_chats_are_ignored(chat: Chatter, database: AsyncEngine) -> None:
    chat.chat = Chat(id=-5, type="group")

    assert (await chat.say("/start")).texts == []
    assert await column(database, Account.id) == []


async def test_alert_asks_which_stream_when_there_are_two(
    following: Chatter, database: AsyncEngine
) -> None:
    await following.say(LAUNCH)

    which = await following.say("/alert a giveaway")
    assert list(which.buttons) == ["lofi radio", "launch day"]
    draft = await following.press(which, "launch day")

    assert "Summary of a giveaway" in draft.text
    listed = await following.say("/triggers")
    assert "launch day" in listed.text
    assert await column(database, Trigger.text) == [("a giveaway",)]


async def test_edit_asks_for_new_text_and_recompiles(
    following: Chatter, database: AsyncEngine
) -> None:
    draft = await following.say("/alert a giveaway")

    asked = await following.press(draft, "Edit")
    assert "instead" in asked.text
    refused = await following.say("when they show the slide")
    assert "vision" in refused.text
    redrafted = await following.say("a raffle")

    assert "Summary of a raffle" in redrafted.text
    await following.press(redrafted, "Save")
    assert await column(database, Trigger.text, Trigger.status) == [("a raffle", "active")]


async def test_a_command_abandons_an_edit(following: Chatter, database: AsyncEngine) -> None:
    await following.press(await following.say("/alert a giveaway"), "Edit")
    await following.say("/triggers")

    assert (await following.say("thanks")).texts == []
    assert await column(database, Trigger.text) == [("a giveaway",)]


async def test_triggers_are_paused_resumed_and_deleted(
    following: Chatter, database: AsyncEngine
) -> None:
    await saved_trigger(following)

    listed = await following.say("/triggers")
    assert "Summary of a giveaway" in listed.text
    assert list(listed.buttons) == ["Pause", "Delete"]
    paused = await following.press(listed, "Pause")
    assert await column(database, Trigger.status) == [("paused",)]
    resumed = await following.press(paused, "Resume")
    assert await column(database, Trigger.status) == [("active",)]
    assert "Deleted" in (await following.press(resumed, "Delete")).text
    assert await column(database, Trigger.status) == [("deleted",)]
    assert "no alerts" in (await following.say("/triggers")).text


async def test_an_unsaved_draft_can_be_saved_from_the_list(following: Chatter) -> None:
    await following.say("/alert a giveaway")

    assert list((await following.say("/triggers")).buttons) == ["Save", "Delete"]


async def test_unfollow_picks_a_stream(following: Chatter, database: AsyncEngine) -> None:
    await following.say(LAUNCH)

    which = await following.say("/unfollow")
    done = await following.press(which, "lofi radio")

    assert "Unfollowed" in done.text
    assert list((await following.say("/unfollow")).buttons) == ["launch day"]
    assert len(await column(database, Follow.id)) == 1
    assert "don't follow" in (await following.press(which, "lofi radio")).text


async def test_settings_toggle_automatic_and_hype_alerts(
    following: Chatter, database: AsyncEngine
) -> None:
    settings = await following.say("/settings")
    assert list(settings.buttons) == ["Automatic: on", "Hype: on"]

    after = await following.press(settings, "Hype: on")
    assert list(after.buttons) == ["Automatic: on", "Hype: off"]
    after = await following.press(after, "Automatic: on")
    assert list(after.buttons) == ["Automatic: off", "Hype: off"]
    assert await column(database, Follow.auto_alerts, Follow.hype_alerts) == [(False, False)]


async def test_automatic_alerts_default_to_off_once_a_trigger_is_active(
    following: Chatter,
) -> None:
    await saved_trigger(following)

    assert "Automatic: off" in (await following.say("/settings")).buttons


async def test_every_api_call_carries_a_five_minute_token_for_that_user(
    following: Chatter, settings: Settings, database: AsyncEngine, sent: list[Request]
) -> None:
    await following.say(LAUNCH)
    await following.press(await following.say("/alert a giveaway"), "launch day")
    listed = await following.say("/triggers")
    await following.press(listed, "Delete")
    await following.press(await following.say("/settings"), "Hype: on")
    await following.press(await following.say("/unfollow"), "lofi radio")

    [(user,)] = await column(database, Account.id)
    assert settings.auth.jwt_secret is not None
    assert {request.method for request in sent} == {"GET", "POST", "PATCH", "DELETE"}
    for request in sent:
        claims = jwt.decode(
            request.headers["Authorization"].removeprefix("Bearer "),
            settings.auth.jwt_secret.get_secret_value(),
            algorithms=["HS256"],
            audience="stakeout-api",
        )
        assert claims["sub"] == str(user)
        assert claims["exp"] - claims["iat"] == 300


async def test_the_vote_buttons_store_and_change_feedback(
    chat: Chatter, database: AsyncEngine
) -> None:
    await chat.say("/start")
    async with database.begin() as conn:
        user = await conn.scalar(select(Account.id))
        stream = await conn.scalar(
            insert(Stream)
            .values(stream_id="yt:one", platform="youtube", url="x", status="live")
            .returning(Stream.id)
        )
        alert = await conn.scalar(
            insert(Alert)
            .values(
                user_id=user,
                stream_id=stream,
                kind="trigger",
                stream_time=1,
                title="t",
                decision={},
                source_created_at=datetime.now(UTC),
            )
            .returning(Alert.id)
        )

    up = await chat.tap(f"fb:{alert}:up")
    assert (up.texts, up.toasts) == ([], ["Thanks, noted 👍"])
    down = await chat.tap(f"fb:{alert}:down")
    assert down.toasts == ["Thanks, noted 👎"]

    assert await column(database, Feedback.alert_id, Feedback.rating) == [(alert, -1)]
