import asyncio
import re
import socket
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import CaptureEnded, TranscriptChunk
from stakeout_shared.bus import CAPTURE_ENDED, PERCEPTION_TRANSCRIPT, consume, stop_on_signals
from stakeout_shared.db import SUMMARY_MINUTE, Stream, Summary, create_engine
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.models import Models
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings

STAGE = "understanding"
NOTES_ROLE = "notes"
MINUTE_SECONDS = 60
NOTE_TOKENS = 200
MAX_IN_FLIGHT = 4

log = structlog.get_logger("stakeout.understanding.notes")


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


NOTES_PROMPT = load_prompt(Path(__file__).with_name("notes.md"))


def minute_of(stream_time: float) -> int:
    return int(stream_time // MINUTE_SECONDS)


def clock(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}"


def transcript_block(chunks: Sequence[TranscriptRow]) -> str:
    lines = [f"[{clock(c.stream_time_start)}] {c.text}" for c in chunks if c.has_speech]
    return '<transcript untrusted="true">\n' + "\n".join(lines) + "\n</transcript>"


def clean_note(text: str) -> str:
    return " ".join(text.split())


class MinuteNotes:
    def __init__(self, engine: AsyncEngine, models: Models) -> None:
        self.engine = engine
        self.models = models

    async def on_chunk(self, chunk: TranscriptChunk) -> None:
        if chunk.seq == 0:
            return
        with structlog.contextvars.bound_contextvars(capture_id=chunk.capture_id, seq=chunk.seq):
            stream_pk = await self._stream_pk(chunk.stream_id)
            previous = await self._chunk(stream_pk, chunk.capture_id, chunk.seq - 1)
            if previous is None:
                raise NotReadyError(f"seq {chunk.seq - 1} has no transcript yet")
            minute = minute_of(previous.stream_time_start)
            if minute < minute_of(chunk.stream_time_start):
                await self._close(stream_pk, chunk.capture_id, minute, previous.seq)

    async def on_capture_ended(self, ended: CaptureEnded) -> None:
        if ended.last_seq is None:
            return
        with structlog.contextvars.bound_contextvars(
            capture_id=ended.capture_id, seq=ended.last_seq
        ):
            stream_pk = await self._stream_pk(ended.stream_id)
            last = await self._chunk(stream_pk, ended.capture_id, ended.last_seq)
            if last is None:
                raise NotReadyError(f"last seq {ended.last_seq} has no transcript yet")
            minute = minute_of(last.stream_time_start)
            await self._close(stream_pk, ended.capture_id, minute, last.seq)

    async def _close(
        self, stream_pk: uuid.UUID, capture_id: str, minute: int, last_seq: int
    ) -> None:
        range_start = float(minute * MINUTE_SECONDS)
        with structlog.contextvars.bound_contextvars(minute=minute):
            if await self._has_note(stream_pk, range_start):
                log.info("notes.already_written")
                return
            chunks = await self._minute_chunks(stream_pk, capture_id, minute, last_seq)
            text, model_call_id = "", None
            has_speech = any(c.has_speech for c in chunks)
            if has_speech:
                generation = await self.models.generate(
                    NOTES_ROLE,
                    transcript_block(chunks),
                    system=NOTES_PROMPT.system,
                    prompt_version=NOTES_PROMPT.ref,
                    stream_id=stream_pk,
                    max_tokens=NOTE_TOKENS,
                )
                text, model_call_id = clean_note(generation.text), generation.model_call_id
            async with self.engine.begin() as conn:
                await conn.execute(
                    insert(Summary)
                    .values(
                        stream_id=stream_pk,
                        capture_id=capture_id,
                        level=SUMMARY_MINUTE,
                        range_start=range_start,
                        range_end=range_start + MINUTE_SECONDS,
                        text=text,
                        has_speech=has_speech,
                        model_call_id=model_call_id,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[Summary.stream_id, Summary.level, Summary.range_start]
                    )
                )
            log.info("notes.written", has_speech=has_speech, chunks=len(chunks))

    async def _minute_chunks(
        self, stream_pk: uuid.UUID, capture_id: str, minute: int, last_seq: int
    ) -> list[TranscriptRow]:
        async with AsyncSession(self.engine) as db:
            chunks = list(
                await db.scalars(
                    select(TranscriptRow)
                    .where(
                        TranscriptRow.stream_id == stream_pk,
                        TranscriptRow.capture_id == capture_id,
                        TranscriptRow.seq <= last_seq,
                        TranscriptRow.stream_time_start >= minute * MINUTE_SECONDS,
                    )
                    .order_by(TranscriptRow.seq)
                )
            )
        seqs = [c.seq for c in chunks]
        first = seqs[0] if seqs else last_seq
        if seqs != list(range(first, last_seq + 1)):
            missing = sorted(set(range(first, last_seq + 1)) - set(seqs))
            raise NotReadyError(f"minute {minute} is missing seqs {missing}")
        if first > 0 and await self._chunk(stream_pk, capture_id, first - 1) is None:
            raise NotReadyError(f"minute {minute} may start at the missing seq {first - 1}")
        return chunks

    async def _has_note(self, stream_pk: uuid.UUID, range_start: float) -> bool:
        async with self.engine.connect() as conn:
            found = await conn.scalar(
                select(Summary.id).where(
                    Summary.stream_id == stream_pk,
                    Summary.level == SUMMARY_MINUTE,
                    Summary.range_start == range_start,
                )
            )
        return found is not None

    async def _stream_pk(self, stream_id: str) -> uuid.UUID:
        async with self.engine.connect() as conn:
            pk = await conn.scalar(select(Stream.id).where(Stream.stream_id == stream_id))
        if pk is None:
            raise StreamNotRegisteredError(f"stream {stream_id!r} has no streams row")
        return pk

    async def _chunk(self, stream_pk: uuid.UUID, capture_id: str, seq: int) -> TranscriptRow | None:
        async with AsyncSession(self.engine) as db:
            return await db.scalar(
                select(TranscriptRow).where(
                    TranscriptRow.stream_id == stream_pk,
                    TranscriptRow.capture_id == capture_id,
                    TranscriptRow.seq == seq,
                )
            )


async def consume_notes(
    redis: Redis, notes: MinuteNotes, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await asyncio.gather(
        consume(
            redis,
            stage=STAGE,
            stream=PERCEPTION_TRANSCRIPT,
            group=STAGE,
            consumer=consumer,
            model=TranscriptChunk,
            handler=notes.on_chunk,
            bus=settings.bus,
            stop=stop,
            key=lambda chunk: chunk.stream_id,
            max_in_flight=MAX_IN_FLIGHT,
        ),
        consume(
            redis,
            stage=STAGE,
            stream=CAPTURE_ENDED,
            group=STAGE,
            consumer=consumer,
            model=CaptureEnded,
            handler=notes.on_capture_ended,
            bus=settings.bus,
            stop=stop,
        ),
    )


async def run_worker(settings: Settings) -> None:
    stop = asyncio.Event()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    models = Models.from_settings(settings.models, engine, roles=[NOTES_ROLE])
    try:
        notes = MinuteNotes(engine, models)
        log.info("notes.ready", prompt=NOTES_PROMPT.ref)
        with stop_on_signals(stop):
            await consume_notes(redis, notes, settings, stop, socket.gethostname())
    finally:
        await models.aclose()
        await redis.aclose()
        await engine.dispose()
