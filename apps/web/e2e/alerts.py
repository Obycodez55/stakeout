"""Stores trigger alerts for whoever follows the stream, as the alert engine would.

Usage: alerts.py <stream uuid> <json list of {title, quote, start, quiet}>
"""

import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from stakeout_shared.db import ALERT_TRIGGER, Alert, Follow, create_engine
from stakeout_shared.settings import get_settings


async def main(pk: uuid.UUID, alerts: list[dict[str, Any]]) -> None:
    engine = create_engine(get_settings().database)
    async with AsyncSession(engine) as db, db.begin():
        user = (await db.scalars(select(Follow.user_id).where(Follow.stream_id == pk))).one()
        for wanted in alerts:
            db.add(
                Alert(
                    user_id=user,
                    stream_id=pk,
                    kind=ALERT_TRIGGER,
                    stream_time=wanted["start"],
                    title=wanted["title"],
                    quote=wanted["quote"],
                    quiet=wanted["quiet"],
                    decision={},
                    source_created_at=datetime.now(UTC),
                )
            )
    await engine.dispose()


asyncio.run(main(uuid.UUID(sys.argv[1]), json.loads(sys.argv[2])))
