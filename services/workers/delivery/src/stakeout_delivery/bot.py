from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import structlog
from aiogram import Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, ExceptionTypeFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_shared.auth import mint_token
from stakeout_shared.db import (
    TRIGGER_ACTIVE,
    TRIGGER_DRAFT,
    TRIGGER_PAUSED,
    find_telegram_user,
    upsert_telegram_user,
)
from stakeout_shared.telegram_link import (
    LinkOutcome,
    LinkResult,
    link_telegram,
    offer_telegram_link,
)

TOKEN_TTL = timedelta(minutes=5)
FOLLOW_FIRST = "Follow a stream first: /follow <link>"
HELP = (
    "I watch live streams and tell you when something happens.\n\n"
    "/follow <link> - watch a YouTube, Twitch or HLS stream\n"
    "/alert <what to watch for> - e.g. /alert when they announce the price\n"
    "/triggers - pause, resume or delete your alerts\n"
    "/settings - automatic and hype alerts\n"
    "/unfollow - stop following a stream"
)

LINK_REPLIES = {
    LinkOutcome.CONNECTED: "Connected to your Stakeout account.",
    LinkOutcome.ALREADY_CONNECTED: "Already connected.",
    LinkOutcome.TAKEN: (
        "This Telegram account is connected to another Stakeout account. Disconnect it there first."
    ),
    LinkOutcome.EXPIRED: (
        "That link has expired. Open Settings in Stakeout and press Connect Telegram again."
    ),
}

log = structlog.get_logger("stakeout.delivery.bot")


class Refused(Exception):
    pass


class Editing(StatesGroup):
    text = State()


class Api:
    def __init__(self, engine: AsyncEngine, http: httpx.AsyncClient, secret: SecretStr) -> None:
        self.engine = engine
        self.http = http
        self.secret = secret

    async def call(
        self, telegram_user_id: int, method: str, path: str, json: dict[str, Any] | None = None
    ) -> Any:
        user = await find_telegram_user(self.engine, telegram_user_id)
        if user is None:
            raise Refused("Send /start first.")
        headers = {"Authorization": f"Bearer {mint_token(self.secret, user, TOKEN_TTL)}"}
        try:
            response = await self.http.request(method, path, json=json, headers=headers)
        except httpx.HTTPError as exc:
            log.warning("bot.api_unreachable", path=path, error=type(exc).__name__)
            raise Refused("I can't reach Stakeout right now. Try again in a minute.") from exc
        if response.is_error:
            try:
                message = str(response.json()["error"]["message"])
            except (ValueError, KeyError, TypeError):
                log.warning("bot.api_error", path=path, status=response.status_code)
                message = "Something went wrong. Try again in a minute."
            raise Refused(message)
        return response.json() if response.content else None


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _link_reply(linked: LinkResult) -> str:
    if linked.outcome is LinkOutcome.MERGED:
        # Triggers are what /alert makes, so they are "alerts" to the person reading this.
        moved = f"{_count(linked.streams, 'stream')} and {_count(linked.triggers, 'alert')}"
        return f"Connected. {moved} moved to your account."
    return LINK_REPLIES[linked.outcome]


def _link_question(offer: LinkResult) -> str:
    if offer.outcome is LinkOutcome.MERGED:
        moved = f"{_count(offer.streams, 'stream')} and {_count(offer.triggers, 'alert')}"
        effect = f"Your {moved} will move to it, and this can't be undone."
    else:
        effect = "Its alerts will come here."
    return (
        f"Connect this chat to the Stakeout account {offer.account}? {effect} "
        "Only press Connect if that account is yours."
    )


def _keyboard(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in rows
        ]
    )


def _name(stream: dict[str, Any]) -> str:
    return str(stream["title"] or stream["url"])[:60]


def _pick(follows: list[dict[str, Any]], action: str) -> InlineKeyboardMarkup:
    return _keyboard(*([(_name(f["stream"]), f"{action}:{f['stream']['id']}")] for f in follows))


def _draft(trigger: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    compiled = trigger["compiled"]
    watching = ", ".join(compiled["keywords"]) or "how excited the stream gets"
    if trigger["kind"] == "one_shot":
        fires = "once"
    else:
        fires = f"every time, at most every {trigger['cooldown_s'] // 60} min"
    text = f"{compiled['summary']}\n\nListening for: {watching}\nAlerts: {fires}"
    buttons = [("Save", f"save:{trigger['id']}"), ("Edit", f"edit:{trigger['id']}")]
    return text, _keyboard(buttons)


def _card(trigger: dict[str, Any], stream: str) -> tuple[str, InlineKeyboardMarkup]:
    status = trigger["status"]
    text = f"{trigger['compiled']['summary']}\n{stream} - {status}"
    actions = {
        TRIGGER_DRAFT: [("Save", "activate")],
        TRIGGER_ACTIVE: [("Pause", "pause")],
        TRIGGER_PAUSED: [("Resume", "activate")],
    }.get(status, [])
    buttons = [(label, f"t:{action}:{trigger['id']}") for label, action in actions]
    return text, _keyboard([*buttons, ("Delete", f"t:delete:{trigger['id']}")])


async def _follows(api: Api, user: int) -> list[dict[str, Any]]:
    follows: list[dict[str, Any]] = (await api.call(user, "GET", "/v1/follows"))["items"]
    if not follows:
        raise Refused(FOLLOW_FIRST)
    return follows


async def _triggers(api: Api, user: int, stream: str) -> list[dict[str, Any]]:
    listed = await api.call(user, "GET", f"/v1/streams/{stream}/triggers")
    return list(listed["items"])


async def _settings_card(
    api: Api, user: int, follow: dict[str, Any]
) -> tuple[str, InlineKeyboardMarkup]:
    stream = follow["stream"]["id"]
    auto = follow["auto_alerts"]
    if auto is None:
        triggers = await _triggers(api, user, stream)
        auto = all(t["status"] != TRIGGER_ACTIVE for t in triggers)
    buttons = [
        (f"{label}: {'on' if on else 'off'}", f"set:{key}:{stream}:{int(not on)}")
        for label, key, on in (("Automatic", "a", auto), ("Hype", "h", follow["hype_alerts"]))
    ]
    return _name(follow["stream"]), _keyboard(buttons)


async def _create_trigger(api: Api, user: int, stream: str, text: str, message: Message) -> None:
    trigger = await api.call(user, "POST", f"/v1/streams/{stream}/triggers", {"text": text})
    body, buttons = _draft(trigger)
    await message.answer(body, reply_markup=buttons)


async def _shown(query: CallbackQuery) -> Message:
    await query.answer()
    if not isinstance(query.message, Message):
        raise Refused("That message is too old. Send the command again.")
    return query.message


async def _commands_abandon_an_edit(
    handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
    event: TelegramObject,
    data: dict[str, Any],
) -> Any:
    if isinstance(event, Message) and (event.text or "").startswith("/"):
        await data["state"].clear()
    return await handler(event, data)


def create_router(engine: AsyncEngine, api: Api) -> Router:
    router = Router()
    router.message.filter(F.chat.type == "private")

    router.message.outer_middleware(_commands_abandon_an_edit)

    @router.errors(ExceptionTypeFilter(Refused))
    async def refused(event: ErrorEvent) -> None:
        update = event.update
        message = update.message
        if update.callback_query is not None:
            await update.callback_query.answer()
            if isinstance(update.callback_query.message, Message):
                message = update.callback_query.message
        if message is not None:
            await message.answer(str(event.exception))

    @router.message(Command("start"))
    async def start(message: Message, command: CommandObject) -> None:
        assert message.from_user is not None
        user, chat = message.from_user.id, message.chat.id
        if command.args:
            offer = await offer_telegram_link(engine, command.args, user)
            if offer.outcome in (LinkOutcome.CONNECTED, LinkOutcome.MERGED):
                button = _keyboard([("Connect", f"link:{command.args}")])
                await message.answer(_link_question(offer), reply_markup=button)
                return
            if offer.outcome is LinkOutcome.ALREADY_CONNECTED:
                # Alerts start again if the chat was dropped for having blocked the bot.
                await upsert_telegram_user(engine, user, chat)
            await message.answer(_link_reply(offer))
            return
        await upsert_telegram_user(engine, user, chat)
        await message.answer(HELP)

    @router.callback_query(F.data.startswith("link:"))
    async def link(query: CallbackQuery) -> None:
        assert query.data is not None
        message = await _shown(query)
        code = query.data.removeprefix("link:")
        try:
            linked = await link_telegram(engine, code, query.from_user.id, message.chat.id)
        except SQLAlchemyError:
            log.exception("bot.link_failed")
            await message.answer("That didn't work. Press Connect again.")
            return
        await message.edit_text(_link_reply(linked))

    @router.message(Command("follow"))
    async def follow(message: Message, command: CommandObject) -> None:
        assert message.from_user is not None
        if not command.args:
            await message.answer("Send /follow followed by the stream's link.")
            return
        body = {"url": command.args.strip()}
        followed = await api.call(message.from_user.id, "POST", "/v1/follows", body)
        await message.answer(
            f"Following {_name(followed['stream'])}.\n"
            "Now tell me what to watch for: /alert when they announce the price"
        )

    @router.message(Command("alert"))
    async def alert(message: Message, command: CommandObject, state: FSMContext) -> None:
        assert message.from_user is not None
        if not command.args:
            await message.answer("Send /alert followed by what to watch for.")
            return
        follows = await _follows(api, message.from_user.id)
        if len(follows) > 1:
            await state.update_data(alert=command.args)
            await message.answer("Which stream?", reply_markup=_pick(follows, "pick"))
        else:
            stream = follows[0]["stream"]["id"]
            await _create_trigger(api, message.from_user.id, stream, command.args, message)

    @router.message(Command("triggers"))
    async def triggers(message: Message) -> None:
        assert message.from_user is not None
        user = message.from_user.id
        cards = [
            _card(trigger, _name(f["stream"]))
            for f in await _follows(api, user)
            for trigger in await _triggers(api, user, f["stream"]["id"])
        ]
        if not cards:
            await message.answer("You have no alerts yet. Add one with /alert")
        for text, buttons in cards:
            await message.answer(text, reply_markup=buttons)

    @router.message(Command("settings"))
    async def settings(message: Message) -> None:
        assert message.from_user is not None
        for f in await _follows(api, message.from_user.id):
            text, buttons = await _settings_card(api, message.from_user.id, f)
            await message.answer(text, reply_markup=buttons)

    @router.message(Command("unfollow"))
    async def unfollow(message: Message) -> None:
        assert message.from_user is not None
        follows = await _follows(api, message.from_user.id)
        await message.answer(
            "Stop following which stream? Its alerts are deleted too.",
            reply_markup=_pick(follows, "unf"),
        )

    @router.message(Editing.text, F.text, ~F.text.startswith("/"))
    async def edited(message: Message, state: FSMContext) -> None:
        assert message.from_user is not None
        trigger_id = (await state.get_data())["trigger"]
        path = f"/v1/triggers/{trigger_id}"
        trigger = await api.call(message.from_user.id, "PATCH", path, {"text": message.text})
        await state.clear()
        body, buttons = _draft(trigger)
        await message.answer(body, reply_markup=buttons)

    @router.callback_query(F.data.startswith("pick:"))
    async def pick(query: CallbackQuery, state: FSMContext) -> None:
        assert query.data is not None
        message = await _shown(query)
        text = (await state.get_data()).get("alert")
        if text is None:
            raise Refused("I've lost track of that one. Send /alert again.")
        await state.clear()
        stream = query.data.removeprefix("pick:")
        await _create_trigger(api, query.from_user.id, stream, text, message)

    @router.callback_query(F.data.startswith("save:"))
    async def save(query: CallbackQuery) -> None:
        assert query.data is not None
        message = await _shown(query)
        path = f"/v1/triggers/{query.data.removeprefix('save:')}"
        await api.call(query.from_user.id, "PATCH", path, {"status": TRIGGER_ACTIVE})
        await message.edit_text(f"Saved. I'm watching.\n\n{message.text}")

    @router.callback_query(F.data.startswith("edit:"))
    async def edit(query: CallbackQuery, state: FSMContext) -> None:
        assert query.data is not None
        message = await _shown(query)
        await state.set_state(Editing.text)
        await state.update_data(trigger=query.data.removeprefix("edit:"))
        await message.answer("What should I watch for instead?")

    @router.callback_query(F.data.startswith("t:"))
    async def change(query: CallbackQuery) -> None:
        assert query.data is not None
        message = await _shown(query)
        user = query.from_user.id
        _, action, trigger_id = query.data.split(":")
        path = f"/v1/triggers/{trigger_id}"
        if action == "delete":
            await api.call(user, "DELETE", path)
            await message.edit_text("Deleted.")
            return
        status = TRIGGER_ACTIVE if action == "activate" else TRIGGER_PAUSED
        trigger = await api.call(user, "PATCH", path, {"status": status})
        names = {f["stream"]["id"]: _name(f["stream"]) for f in await _follows(api, user)}
        text, buttons = _card(trigger, names[trigger["stream_id"]])
        await message.edit_text(text, reply_markup=buttons)

    @router.callback_query(F.data.startswith("set:"))
    async def toggle(query: CallbackQuery) -> None:
        assert query.data is not None
        message = await _shown(query)
        _, key, stream, value = query.data.split(":")
        field = "auto_alerts" if key == "a" else "hype_alerts"
        path = f"/v1/follows/{stream}"
        followed = await api.call(query.from_user.id, "PATCH", path, {field: value == "1"})
        text, buttons = await _settings_card(api, query.from_user.id, followed)
        await message.edit_text(text, reply_markup=buttons)

    @router.callback_query(F.data.startswith("unf:"))
    async def unfollowed(query: CallbackQuery) -> None:
        assert query.data is not None
        message = await _shown(query)
        stream = query.data.removeprefix("unf:")
        await api.call(query.from_user.id, "DELETE", f"/v1/follows/{stream}")
        await message.edit_text("Unfollowed.")

    @router.callback_query(F.data.startswith("fb:"))
    async def vote(query: CallbackQuery) -> None:
        assert query.data is not None
        _, alert_id, choice = query.data.split(":")
        rating, mark = (1, "👍") if choice == "up" else (-1, "👎")
        path = f"/v1/alerts/{alert_id}/feedback"
        await api.call(query.from_user.id, "POST", path, {"rating": rating})
        await query.answer(f"Thanks, noted {mark}")

    return router


def create_dispatcher(
    engine: AsyncEngine, http: httpx.AsyncClient, secret: SecretStr
) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.include_router(create_router(engine, Api(engine, http, secret)))
    return dispatcher
