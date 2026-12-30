import asyncio
import contextlib
import socket

import structlog

from stakeout_shared.bus import stop_on_signals
from stakeout_shared.db import create_engine
from stakeout_shared.models import Models
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings, TriggersSettings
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


async def expire(cascade: Cascade, settings: TriggersSettings) -> None:
    unchecked = await cascade.close_captures()
    await expire_ended(
        cascade.engine,
        grace_s=settings.expiry_grace_s,
        max_s=settings.expiry_max_s,
        unchecked=unchecked,
    )


async def expire_loop(cascade: Cascade, settings: TriggersSettings, stop: asyncio.Event) -> None:
    stopped = asyncio.ensure_future(stop.wait())
    while not stop.is_set():
        round_ = asyncio.ensure_future(expire(cascade, settings))
        # A round can be waiting on a model; what it leaves is picked up after a restart.
        await asyncio.wait({round_, stopped}, return_when=asyncio.FIRST_COMPLETED)
        round_.cancel()
        try:
            await round_
        except asyncio.CancelledError:
            log.info("triggers.expiry_interrupted")
        except Exception:
            log.exception("triggers.expiry_failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), EXPIRY_INTERVAL_S)


async def run_worker(settings: Settings) -> None:
    stop = asyncio.Event()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    models = Models.from_settings(settings.models, engine, roles=[VERIFIER_ROLE, CONFIRMER_ROLE])
    cascade = Cascade(engine, models, settings.triggers, redis, settings.bus)
    try:
        log.info("triggers.ready", prompts=[VERIFIER_PROMPT.ref, CONFIRMER_PROMPT.ref])
        with stop_on_signals(stop):
            await asyncio.gather(
                consume_cascade(
                    redis,
                    cascade,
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
                expire_loop(cascade, settings.triggers, stop),
            )
    finally:
        await models.aclose()
        await redis.aclose()
        await engine.dispose()
