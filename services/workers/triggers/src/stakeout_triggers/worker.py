import asyncio
import contextlib
import socket

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_shared.bus import stop_on_signals
from stakeout_shared.db import create_engine
from stakeout_shared.models import Models
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_triggers.alerts import expire_ended
from stakeout_triggers.auto import AutoAlerts, consume_auto_alerts
from stakeout_triggers.cascade import (
    CONFIRMER_PROMPT,
    CONFIRMER_ROLE,
    VERIFIER_PROMPT,
    VERIFIER_ROLE,
    Cascade,
    consume_cascade,
)
from stakeout_triggers.hype import HypeAlerts, consume_hype_alerts

EXPIRY_INTERVAL_S = 10.0

log = structlog.get_logger("stakeout.triggers")


async def expire_loop(engine: AsyncEngine, grace_s: float, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await expire_ended(engine, grace_s)
        except Exception:
            log.exception("triggers.expiry_failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), EXPIRY_INTERVAL_S)


async def run_worker(settings: Settings) -> None:
    stop = asyncio.Event()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    models = Models.from_settings(settings.models, engine, roles=[VERIFIER_ROLE, CONFIRMER_ROLE])
    try:
        log.info("triggers.ready", prompts=[VERIFIER_PROMPT.ref, CONFIRMER_PROMPT.ref])
        with stop_on_signals(stop):
            await asyncio.gather(
                consume_cascade(
                    redis,
                    Cascade(engine, models, settings.triggers, redis, settings.bus),
                    settings,
                    stop,
                    socket.gethostname(),
                ),
                consume_hype_alerts(
                    redis,
                    HypeAlerts(engine, settings.triggers, redis, settings.bus),
                    settings,
                    stop,
                    socket.gethostname(),
                ),
                consume_auto_alerts(
                    redis,
                    AutoAlerts(engine, settings.triggers, redis, settings.bus),
                    settings,
                    stop,
                    socket.gethostname(),
                ),
                expire_loop(engine, settings.triggers.expiry_grace_s, stop),
            )
    finally:
        await models.aclose()
        await redis.aclose()
        await engine.dispose()
