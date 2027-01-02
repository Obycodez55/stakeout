from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from stakeout_api.alerts import router as alerts_router
from stakeout_api.auth import router as auth_router
from stakeout_api.browsers import router as browsers_router
from stakeout_api.errors import install_error_handlers
from stakeout_api.events import Hub
from stakeout_api.events import router as events_router
from stakeout_api.follows import router as follows_router
from stakeout_api.health import router as health_router
from stakeout_api.ingest import router as ingest_router
from stakeout_api.internal_auth import router as internal_auth_router
from stakeout_api.push import router as push_router
from stakeout_api.streams import Resolve
from stakeout_api.streams import router as streams_router
from stakeout_api.telegram import router as telegram_router
from stakeout_api.timeline import router as timeline_router
from stakeout_api.triggers import Compile
from stakeout_api.triggers import router as triggers_router
from stakeout_shared.compiler import COMPILER_ROLE, compile_trigger
from stakeout_shared.db import create_engine
from stakeout_shared.models import Models
from stakeout_shared.platforms import resolve as resolve_stream
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client


def create_app(
    settings: Settings, resolve: Resolve = resolve_stream, compile: Compile | None = None
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        app.state.resolve = resolve
        app.state.engine = create_engine(settings.database)
        app.state.redis = create_redis(settings.redis)
        models = None
        if compile is None:
            models = Models.from_settings(settings.models, app.state.engine, [COMPILER_ROLE])
            app.state.compile = partial(compile_trigger, models)
        else:
            app.state.compile = compile
        app.state.hub = Hub(app.state.redis, app.state.engine)
        await app.state.hub.start()
        try:
            async with create_s3_client(settings.storage) as s3:
                app.state.s3 = s3
                yield
        finally:
            await app.state.hub.stop()
            if models is not None:
                await models.aclose()
            await app.state.redis.aclose()
            await app.state.engine.dispose()

    app = FastAPI(title="Stakeout", lifespan=lifespan)
    install_error_handlers(app)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.api.origins,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Last-Event-ID"],
    )
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(internal_auth_router)
    app.include_router(streams_router)
    app.include_router(timeline_router)
    app.include_router(events_router)
    app.include_router(follows_router)
    app.include_router(triggers_router)
    app.include_router(alerts_router)
    app.include_router(push_router)
    app.include_router(browsers_router)
    app.include_router(ingest_router)
    app.include_router(telegram_router)
    return app
