"""Stores hype points and, when asked, announces them on the bus as the hype worker would.

Usage: hype.py <stream uuid> <json list of {start, score, publish}>
"""

import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_contracts import HypePoint as HypeMessage
from stakeout_shared.bus import UNDERSTANDING_HYPE, publish
from stakeout_shared.db import HypePoint, Stream, create_engine
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import get_settings


async def main(pk: uuid.UUID, points: list[dict[str, Any]]) -> None:
    settings = get_settings()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    async with AsyncSession(engine) as db, db.begin():
        stream_id = (await db.get_one(Stream, pk)).stream_id
        await db.execute(
            insert(HypePoint),
            [
                {
                    "stream_id": pk,
                    "window_start": point["start"],
                    "window_end": point["start"] + 10,
                    "score": point["score"],
                    "components": {},
                }
                for point in points
            ],
        )
    for point in points:
        if not point["publish"]:
            continue
        message = HypeMessage(
            stream_id=stream_id,
            window_start=point["start"],
            window_end=point["start"] + 10,
            score=point["score"],
            created_at=datetime.now(UTC),
        )
        await publish(
            redis, UNDERSTANDING_HYPE, "HypePoint", str(uuid.uuid4()), message, settings.bus
        )
    await redis.aclose()
    await engine.dispose()


asyncio.run(main(uuid.UUID(sys.argv[1]), json.loads(sys.argv[2])))
