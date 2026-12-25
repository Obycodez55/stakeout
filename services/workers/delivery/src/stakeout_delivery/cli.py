import argparse
import asyncio
import socket

import aiohttp
import httpx
import structlog
from aiogram import Bot
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_delivery.bot import create_dispatcher
from stakeout_delivery.push import PushDelivery, consume_push, new_vapid_keys
from stakeout_delivery.worker import TelegramDelivery, consume_telegram
from stakeout_shared.bus import stop_on_signals
from stakeout_shared.db import create_engine
from stakeout_shared.logging import configure_logging
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings, SettingsError, get_settings

log = structlog.get_logger("stakeout.delivery.cli")

# Following resolves the stream and a new trigger is compiled inside the request.
API_TIMEOUT_SECONDS = 90.0


async def _bot(settings: Settings, token: str) -> None:
    assert settings.auth.jwt_secret is not None
    engine = create_engine(settings.database)
    try:
        async with httpx.AsyncClient(
            base_url=settings.telegram.api_url, timeout=API_TIMEOUT_SECONDS
        ) as http:
            dispatcher = create_dispatcher(engine, http, settings.auth.jwt_secret)
            await dispatcher.start_polling(Bot(token))
    finally:
        await engine.dispose()


async def _telegram(
    redis: Redis,
    engine: AsyncEngine,
    settings: Settings,
    token: str,
    stop: asyncio.Event,
) -> None:
    bot = Bot(token)
    try:
        delivery = TelegramDelivery(engine, bot, settings.delivery.max_alert_age_s)
        await consume_telegram(redis, delivery, settings, stop, socket.gethostname())
    finally:
        await bot.session.close()


async def _push(
    redis: Redis,
    engine: AsyncEngine,
    settings: Settings,
    private_key: str,
    subject: str,
    stop: asyncio.Event,
) -> None:
    async with aiohttp.ClientSession() as http:
        delivery = PushDelivery(
            engine, http, private_key, subject, settings.delivery.max_alert_age_s
        )
        await consume_push(redis, delivery, settings, stop, socket.gethostname())


async def _worker(settings: Settings) -> None:
    stop = asyncio.Event()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    token = settings.telegram.bot_token
    key, subject = settings.push.vapid_private_key, settings.push.vapid_subject
    try:
        with stop_on_signals(stop):
            async with asyncio.TaskGroup() as channels:
                if token is None:
                    log.warning("delivery.telegram_off", missing="TELEGRAM__BOT_TOKEN")
                else:
                    channels.create_task(
                        _telegram(redis, engine, settings, token.get_secret_value(), stop)
                    )
                if key is None or subject is None:
                    log.warning(
                        "delivery.push_off",
                        missing="PUSH__VAPID_PRIVATE_KEY or PUSH__VAPID_SUBJECT",
                    )
                else:
                    channels.create_task(
                        _push(redis, engine, settings, key.get_secret_value(), subject, stop)
                    )
    finally:
        await redis.aclose()
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="stakeout-delivery")
    parser.add_argument("command", choices=["bot", "worker", "vapid-keys"])
    command = parser.parse_args().command
    if command == "vapid-keys":
        public, private = new_vapid_keys()
        print(f"PUSH__VAPID_PUBLIC_KEY={public}\nPUSH__VAPID_PRIVATE_KEY={private}")
        return
    configure_logging()
    try:
        settings = get_settings()
    except SettingsError as exc:
        parser.exit(1, f"error: {exc}\n")
    token = settings.telegram.bot_token
    if command == "worker":
        if token is None and (
            settings.push.vapid_private_key is None or settings.push.vapid_subject is None
        ):
            parser.exit(1, "error: set TELEGRAM__BOT_TOKEN, or the PUSH__VAPID_ settings\n")
        asyncio.run(_worker(settings))
        return
    if token is None:
        parser.exit(1, "error: TELEGRAM__BOT_TOKEN is not set\n")
    if settings.auth.jwt_secret is None:
        parser.exit(1, "error: AUTH__JWT_SECRET is not set\n")
    asyncio.run(_bot(settings, token.get_secret_value()))


if __name__ == "__main__":
    main()
