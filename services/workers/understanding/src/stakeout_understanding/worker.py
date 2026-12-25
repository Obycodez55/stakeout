import asyncio
import socket

import structlog

from stakeout_shared.bus import stop_on_signals
from stakeout_shared.db import create_engine
from stakeout_shared.models import Models
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_understanding.fuser import FUSER_PROMPT, FUSER_ROLE, Fuser, consume_moments
from stakeout_understanding.hype import HypeMeter, consume_hype
from stakeout_understanding.notes import NOTES_PROMPT, NOTES_ROLE, MinuteNotes, consume_notes

log = structlog.get_logger("stakeout.understanding")


async def run_worker(settings: Settings) -> None:
    stop = asyncio.Event()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    models = Models.from_settings(settings.models, engine, roles=[NOTES_ROLE, FUSER_ROLE])
    consumer = socket.gethostname()
    try:
        log.info("understanding.ready", prompts=[NOTES_PROMPT.ref, FUSER_PROMPT.ref])
        with stop_on_signals(stop):
            await asyncio.gather(
                consume_notes(redis, MinuteNotes(engine, models), settings, stop, consumer),
                consume_moments(
                    redis,
                    Fuser(engine, models, redis, settings.bus),
                    settings,
                    stop,
                    consumer,
                ),
                consume_hype(
                    redis,
                    HypeMeter(engine, settings.hype, redis, settings.bus),
                    settings,
                    stop,
                    consumer,
                ),
            )
    finally:
        await models.aclose()
        await redis.aclose()
        await engine.dispose()
