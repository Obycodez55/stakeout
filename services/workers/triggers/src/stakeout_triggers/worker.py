import asyncio
import socket

import structlog

from stakeout_shared.bus import stop_on_signals
from stakeout_shared.db import create_engine
from stakeout_shared.models import Models
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_triggers.cascade import VERIFIER_PROMPT, VERIFIER_ROLE, Cascade, consume_cascade

log = structlog.get_logger("stakeout.triggers")


async def run_worker(settings: Settings) -> None:
    stop = asyncio.Event()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    models = Models.from_settings(settings.models, engine, roles=[VERIFIER_ROLE])
    try:
        log.info("triggers.ready", prompts=[VERIFIER_PROMPT.ref])
        with stop_on_signals(stop):
            await consume_cascade(
                redis,
                Cascade(engine, models, settings.triggers),
                settings,
                stop,
                socket.gethostname(),
            )
    finally:
        await models.aclose()
        await redis.aclose()
        await engine.dispose()
