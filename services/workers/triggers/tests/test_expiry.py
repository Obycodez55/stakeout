import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine
from triggers_support import Seeded, alert_rows

from stakeout_shared.db import (
    Stream,
    Trigger,
)
from stakeout_triggers.alerts import expire_ended
from stakeout_triggers.cascade import (
    Cascade,
)

pytestmark = pytest.mark.integration


async def trigger_statuses(engine: AsyncEngine) -> dict[uuid.UUID, str]:
    async with engine.connect() as conn:
        rows = await conn.execute(select(Trigger.id, Trigger.status))
        return {pk: status for pk, status in rows}


async def end_stream(engine: AsyncEngine, seconds_ago: float) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(Stream).values(
                status="ended", updated_at=datetime.now(UTC) - timedelta(seconds=seconds_ago)
            )
        )


async def test_an_ended_streams_triggers_expire_and_its_drafts_are_removed(
    seeded: Seeded, database: AsyncEngine
) -> None:
    active = await seeded.trigger("price")
    paused = await seeded.trigger("price", status="paused")
    fired = await seeded.trigger("price", status="fired")
    draft = await seeded.trigger("price", status="draft")
    deleted = await seeded.trigger("price", status="deleted")

    await expire_ended(database, grace_s=60)
    assert (await trigger_statuses(database))[active] == "active"

    await end_stream(database, seconds_ago=61)
    await expire_ended(database, grace_s=60)
    await expire_ended(database, grace_s=60)

    assert await trigger_statuses(database) == {
        active: "expired",
        paused: "expired",
        fired: "expired",
        draft: "deleted",
        deleted: "deleted",
    }


async def test_triggers_outlive_the_end_while_the_transcript_is_still_arriving(
    seeded: Seeded, cascade: Cascade, database: AsyncEngine
) -> None:
    trigger = await seeded.trigger("price")
    await end_stream(database, seconds_ago=3600)
    chunk = await seeded.chunk(0, "the price is out")

    await expire_ended(database, grace_s=60)
    await cascade.on_chunk(chunk)

    assert len(await alert_rows(database)) == 1
    assert (await trigger_statuses(database))[trigger] == "fired"
