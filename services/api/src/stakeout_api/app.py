from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from stakeout_api.health import router as health_router
from stakeout_shared.db import create_engine
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings


def create_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        app.state.engine = create_engine(settings.database)
        app.state.redis = create_redis(settings.redis)
        try:
            yield
        finally:
            await app.state.redis.aclose()
            await app.state.engine.dispose()

    app = FastAPI(title="Stakeout", lifespan=lifespan)
    app.include_router(health_router)
    return app
