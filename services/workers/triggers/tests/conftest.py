import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from redis.asyncio import Redis
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine
from triggers_support import CAPTURE_ID, STREAM_ID, FakeVerifier, Seeded

from stakeout_shared.db import (
    CaptureSession,
    Follow,
    Stream,
    User,
)
from stakeout_shared.models import Models
from stakeout_shared.models.config import load_models_file, resolve_roles
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings, TriggersSettings
from stakeout_triggers.cascade import (
    CONFIRMER_ROLE,
    VERIFIER_ROLE,
    Cascade,
)


@pytest.fixture
def fake() -> FakeVerifier:
    return FakeVerifier()


@pytest.fixture
def strong() -> FakeVerifier:
    return FakeVerifier()


@pytest.fixture
def models(database: AsyncEngine, fake: FakeVerifier, strong: FakeVerifier) -> Models:
    models_file = load_models_file()
    chains = resolve_roles(
        models_file,
        "local",
        {CONFIRMER_ROLE: "strong:stub"},
        [VERIFIER_ROLE, CONFIRMER_ROLE],
    )
    return Models(chains, models_file, {"ollama": fake, "strong": strong}, database)


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
def cascade(database: AsyncEngine, models: Models, redis: Redis, settings: Settings) -> Cascade:
    return Cascade(database, models, TriggersSettings(), redis, settings.bus)


@pytest.fixture
async def seeded(database: AsyncEngine) -> Seeded:
    async with database.begin() as conn:
        stream = await conn.scalar(
            insert(Stream)
            .values(
                stream_id=STREAM_ID,
                platform="youtube",
                url="https://x",
                status="live",
                broadcast_started_at=datetime.now(UTC),
            )
            .returning(Stream.id)
        )
        user = await conn.scalar(insert(User).values(telegram_user_id=1).returning(User.id))
        assert isinstance(stream, uuid.UUID) and isinstance(user, uuid.UUID)
        await conn.execute(
            insert(CaptureSession).values(id=CAPTURE_ID, stream_id=stream, source="file")
        )
        await conn.execute(insert(Follow).values(user_id=user, stream_id=stream))
    return Seeded(database, stream, user)
