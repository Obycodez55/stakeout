import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import CaptureEnded, TranscriptChunk
from stakeout_shared.bus import CAPTURE_ENDED, PERCEPTION_TRANSCRIPT, consume
from stakeout_shared.db import CaptureSession, Stream
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.settings import Settings

STAGE = "understanding"
MAX_IN_FLIGHT = 4


class StreamNotRegisteredError(Exception):
    pass


class NotReadyError(Exception):
    pass


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    system: str

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"


def load_prompt(path: Path) -> Prompt:
    match = re.fullmatch(r"---\n(.*?)\n---\n(.*)", path.read_text(), re.DOTALL)
    if match is None:
        raise ValueError(f"{path} has no front matter")
    meta = dict(line.split(":", 1) for line in match.group(1).splitlines())
    return Prompt(path.stem, meta["version"].strip(), match.group(2).strip())


def clock(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}"


def transcript_lines(chunks: Iterable[TranscriptRow], *, with_seq: bool = False) -> str:
    return "\n".join(
        f"[{f'seq {c.seq} ' if with_seq else ''}{clock(c.stream_time_start)}] {c.text}"
        for c in chunks
        if c.has_speech
    )


def require_seqs(chunks: Sequence[TranscriptRow], first: int, last: int, what: str) -> None:
    seqs = [c.seq for c in chunks]
    if seqs != list(range(first, last + 1)):
        missing = sorted(set(range(first, last + 1)) - set(seqs))
        raise NotReadyError(f"{what} is missing seqs {missing}")


async def stream_pk(engine: AsyncEngine, stream_id: str) -> uuid.UUID:
    async with engine.connect() as conn:
        pk = await conn.scalar(select(Stream.id).where(Stream.stream_id == stream_id))
    if pk is None:
        raise StreamNotRegisteredError(f"stream {stream_id!r} has no streams row")
    return pk


async def get_chunk(
    engine: AsyncEngine, stream: uuid.UUID, capture_id: str, seq: int
) -> TranscriptRow | None:
    async with AsyncSession(engine) as db:
        return await db.scalar(
            select(TranscriptRow).where(
                TranscriptRow.stream_id == stream,
                TranscriptRow.capture_id == capture_id,
                TranscriptRow.seq == seq,
            )
        )


async def ended_last_seq(engine: AsyncEngine, capture_id: str) -> int | None:
    async with engine.connect() as conn:
        return await conn.scalar(
            select(CaptureSession.last_seq).where(
                CaptureSession.id == capture_id, CaptureSession.ended_at.is_not(None)
            )
        )


async def consume_chunks_and_endings(
    redis: Redis,
    settings: Settings,
    stop: asyncio.Event,
    consumer: str,
    *,
    group: str,
    on_chunk: Callable[[TranscriptChunk], Awaitable[None]],
    on_ended: Callable[[CaptureEnded], Awaitable[None]],
) -> None:
    await asyncio.gather(
        consume(
            redis,
            stage=STAGE,
            stream=PERCEPTION_TRANSCRIPT,
            group=group,
            consumer=consumer,
            model=TranscriptChunk,
            handler=on_chunk,
            bus=settings.bus,
            stop=stop,
            key=lambda chunk: chunk.stream_id,
            max_in_flight=MAX_IN_FLIGHT,
        ),
        consume(
            redis,
            stage=STAGE,
            stream=CAPTURE_ENDED,
            group=group,
            consumer=consumer,
            model=CaptureEnded,
            handler=on_ended,
            bus=settings.bus,
            stop=stop,
        ),
    )
