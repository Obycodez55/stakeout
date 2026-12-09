import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_shared.anchor import stream_anchor
from stakeout_shared.db import SOURCE_FILE, SOURCE_SERVER, CaptureSession, Stream

pytestmark = pytest.mark.integration

START = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


async def add_stream(engine: AsyncEngine, broadcast_started_at: datetime | None) -> uuid.UUID:
    pk = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            insert(Stream).values(
                id=pk,
                stream_id=f"yt:{pk.hex[:11]}",
                platform="youtube",
                url="https://example.com",
                status="live",
                broadcast_started_at=broadcast_started_at,
            )
        )
    return pk


async def add_session(
    engine: AsyncEngine, pk: uuid.UUID, source: str, started_at: datetime
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            insert(CaptureSession).values(
                id=uuid.uuid4().hex,
                stream_id=pk,
                source=source,
                started_at=started_at,
                ended_at=started_at + timedelta(minutes=1),
            )
        )


async def test_the_broadcast_start_wins(database: AsyncEngine) -> None:
    pk = await add_stream(database, START)
    await add_session(database, pk, SOURCE_SERVER, START + timedelta(minutes=5))
    async with database.connect() as conn:
        assert await stream_anchor(conn, pk) == START


async def test_without_a_broadcast_start_it_is_the_earliest_server_session(
    database: AsyncEngine,
) -> None:
    pk = await add_stream(database, None)
    await add_session(database, pk, SOURCE_SERVER, START + timedelta(minutes=9))
    await add_session(database, pk, SOURCE_SERVER, START + timedelta(minutes=2))
    await add_session(database, pk, SOURCE_FILE, START)
    async with database.connect() as conn:
        assert await stream_anchor(conn, pk) == START + timedelta(minutes=2)


async def test_no_anchor_until_there_is_a_server_session(database: AsyncEngine) -> None:
    pk = await add_stream(database, None)
    await add_session(database, pk, SOURCE_FILE, START)
    async with database.connect() as conn:
        assert await stream_anchor(conn, pk) is None
