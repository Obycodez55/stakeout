import argparse
import asyncio

import httpx
from aiogram import Bot

from stakeout_delivery.bot import create_dispatcher
from stakeout_shared.db import create_engine
from stakeout_shared.logging import configure_logging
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


def main() -> None:
    parser = argparse.ArgumentParser(prog="stakeout-delivery")
    parser.add_argument("command", choices=["bot"])
    parser.parse_args()
    configure_logging()
    try:
        settings = get_settings()
    except SettingsError as exc:
        parser.exit(1, f"error: {exc}\n")
    if settings.telegram.bot_token is None:
        parser.exit(1, "error: TELEGRAM__BOT_TOKEN is not set\n")
    if settings.auth.jwt_secret is None:
        parser.exit(1, "error: AUTH__JWT_SECRET is not set\n")
    asyncio.run(_bot(settings, settings.telegram.bot_token.get_secret_value()))


if __name__ == "__main__":
    main()
