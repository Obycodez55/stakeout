import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from stakeout_shared.db import SOURCE_EXTENSION, SOURCE_SERVER, CaptureSession, Stream


async def stream_anchor(conn: AsyncConnection, stream_pk: uuid.UUID) -> datetime | None:
    broadcast_started_at = await conn.scalar(
        select(Stream.broadcast_started_at).where(Stream.id == stream_pk)
    )
    if broadcast_started_at is not None:
        return broadcast_started_at
    return await conn.scalar(
        select(func.min(CaptureSession.started_at)).where(
            CaptureSession.stream_id == stream_pk,
            CaptureSession.source.in_((SOURCE_SERVER, SOURCE_EXTENSION)),
        )
    )
