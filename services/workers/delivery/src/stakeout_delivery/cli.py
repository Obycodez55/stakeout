import argparse
import asyncio
import socket

import httpx
from aiogram import Bot

from stakeout_delivery.bot import create_dispatcher
from stakeout_delivery.worker import Delivery, consume_delivery
from stakeout_shared.bus import stop_on_signals
from stakeout_shared.db import create_engine
from stakeout_shared.logging import configure_logging
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings, SettingsError, get_settings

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


async def _worker(settings: Settings, token: str) -> None:
    stop = asyncio.Event()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    bot = Bot(token)
    try:
        delivery = Delivery(engine, bot, settings.delivery.max_alert_age_s)
        with stop_on_signals(stop):
            await consume_delivery(redis, delivery, settings, stop, socket.gethostname())
    finally:
        await bot.session.close()
        await redis.aclose()
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="stakeout-delivery")
    parser.add_argument("command", choices=["bot", "worker"])
    command = parser.parse_args().command
    configure_logging()
    try:
        settings = get_settings()
    except SettingsError as exc:
        parser.exit(1, f"error: {exc}\n")
    if settings.telegram.bot_token is None:
        parser.exit(1, "error: TELEGRAM__BOT_TOKEN is not set\n")
    token = settings.telegram.bot_token.get_secret_value()
    if command == "worker":
        asyncio.run(_worker(settings, token))
        return
    if settings.auth.jwt_secret is None:
        parser.exit(1, "error: AUTH__JWT_SECRET is not set\n")
    asyncio.run(_bot(settings, token))


if __name__ == "__main__":
    main()
