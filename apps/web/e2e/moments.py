"""Stores moments and announces them on the bus, as the understanding worker would.

Usage: moments.py <stream uuid> <json list of {id, start, end, title, publish}>
"""

import asyncio
import json
import sys
import uuid
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_contracts import Moment as MomentMessage
from stakeout_shared.bus import UNDERSTANDING_MOMENT, publish
from stakeout_shared.db import CaptureSession, FuserRun, Moment, Stream, create_engine
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import get_settings


async def main(pk: uuid.UUID, moments: list[dict[str, Any]]) -> None:
    settings = get_settings()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    capture = f"e2e-{pk}"
    async with AsyncSession(engine, expire_on_commit=False) as db, db.begin():
        stream = await db.get_one(Stream, pk)
        await db.execute(
            insert(CaptureSession)
            .values(id=capture, stream_id=pk, source="server")
            .on_conflict_do_nothing()
        )
        run = FuserRun(stream_id=pk, capture_id=capture, window_last_seq=uuid.uuid4().int % 10**8)
        db.add(run)
        await db.flush()
        rows = []
        for wanted in moments:
            values = {
                "stream_time_end": wanted["end"],
                "title": wanted["title"],
            }
            row = await db.scalar(
                insert(Moment)
                .values(
                    id=uuid.UUID(wanted["id"]),
                    stream_id=pk,
                    stream_time_start=wanted["start"],
                    kind="statement",
                    detail="",
                    evidence=[],
                    confidence=0.8,
                    fuser_run_id=run.id,
                    **values,
                )
                .on_conflict_do_update(index_elements=[Moment.id], set_=values)
                .returning(Moment),
                execution_options={"populate_existing": True},
            )
            assert row is not None
            if wanted["publish"]:
                rows.append(row)
    for row in rows:
        message = MomentMessage(
            moment_id=str(row.id),
            stream_id=stream.stream_id,
            stream_time_start=row.stream_time_start,
            stream_time_end=row.stream_time_end,
            kind=row.kind,
            title=row.title,
            created_at=row.created_at,
        )
        await publish(redis, UNDERSTANDING_MOMENT, "Moment", str(row.id), message, settings.bus)
    await redis.aclose()
    await engine.dispose()


asyncio.run(main(uuid.UUID(sys.argv[1]), json.loads(sys.argv[2])))
