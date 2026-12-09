import asyncio
import uuid
from collections.abc import Sequence
from pathlib import Path

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import CaptureEnded, TranscriptChunk
from stakeout_shared.db import SUMMARY_MINUTE, Summary
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.models import Models
from stakeout_shared.settings import Settings
from stakeout_understanding.common import (
    STAGE,
    NotReadyError,
    consume_chunks_and_endings,
    ended_last_seq,
    get_chunk,
    load_prompt,
    require_seqs,
    stream_pk,
    transcript_lines,
)

NOTES_ROLE = "notes"
MINUTE_SECONDS = 60
NOTE_TOKENS = 400

log = structlog.get_logger("stakeout.understanding.notes")

NOTES_PROMPT = load_prompt(Path(__file__).with_name("notes.md"))


def minute_of(stream_time: float) -> int:
    return int(stream_time // MINUTE_SECONDS)


def transcript_block(chunks: Sequence[TranscriptRow]) -> str:
    return '<transcript untrusted="true">\n' + transcript_lines(chunks) + "\n</transcript>"


def clean_note(text: str) -> str:
    return " ".join(text.split())


class MinuteNotes:
    def __init__(self, engine: AsyncEngine, models: Models) -> None:
        self.engine = engine
        self.models = models

    async def on_chunk(self, chunk: TranscriptChunk) -> None:
        with structlog.contextvars.bound_contextvars(capture_id=chunk.capture_id, seq=chunk.seq):
            stream = await stream_pk(self.engine, chunk.stream_id)
            if chunk.seq > 0:
                previous = await get_chunk(self.engine, stream, chunk.capture_id, chunk.seq - 1)
                if previous is None:
                    raise NotReadyError(f"seq {chunk.seq - 1} has no transcript yet")
                minute = minute_of(previous.stream_time_start)
                if minute < minute_of(chunk.stream_time_start):
                    await self._close(stream, chunk.capture_id, minute, previous.seq)
            if await ended_last_seq(self.engine, chunk.capture_id) == chunk.seq:
                await self._flush_last(stream, chunk.capture_id, chunk.seq)

    async def on_capture_ended(self, ended: CaptureEnded) -> None:
        if ended.last_seq is None:
            return
        with structlog.contextvars.bound_contextvars(
            capture_id=ended.capture_id, seq=ended.last_seq
        ):
            stream = await stream_pk(self.engine, ended.stream_id)
            await self._flush_last(stream, ended.capture_id, ended.last_seq)

    async def _flush_last(self, stream: uuid.UUID, capture_id: str, last_seq: int) -> None:
        last = await get_chunk(self.engine, stream, capture_id, last_seq)
        if last is None:
            # The last chunk's own arrival flushes once the session has ended, so waiting here
            # would only dead-letter the ending behind a transcription backlog.
            log.info("notes.flush_deferred")
            return
        await self._close(stream, capture_id, minute_of(last.stream_time_start), last.seq)

    async def _close(self, stream: uuid.UUID, capture_id: str, minute: int, last_seq: int) -> None:
        range_start = float(minute * MINUTE_SECONDS)
        with structlog.contextvars.bound_contextvars(minute=minute):
            if await self._has_note(stream, capture_id, range_start):
                log.info("notes.already_written")
                return
            chunks = await self._minute_chunks(stream, capture_id, minute, last_seq)
            text, model_call_id = "", None
            has_speech = any(c.has_speech for c in chunks)
            if has_speech:
                generation = await self.models.generate(
                    NOTES_ROLE,
                    transcript_block(chunks),
                    system=NOTES_PROMPT.system,
                    prompt_version=NOTES_PROMPT.ref,
                    stream_id=stream,
                    max_tokens=NOTE_TOKENS,
                )
                text, model_call_id = clean_note(generation.text), generation.model_call_id
            async with self.engine.begin() as conn:
                await conn.execute(
                    insert(Summary)
                    .values(
                        stream_id=stream,
                        capture_id=capture_id,
                        level=SUMMARY_MINUTE,
                        range_start=range_start,
                        range_end=range_start + MINUTE_SECONDS,
                        text=text,
                        has_speech=has_speech,
                        model_call_id=model_call_id,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[
                            Summary.stream_id,
                            Summary.capture_id,
                            Summary.level,
                            Summary.range_start,
                        ]
                    )
                )
            log.info("notes.written", has_speech=has_speech, chunks=len(chunks))

    async def _minute_chunks(
        self, stream: uuid.UUID, capture_id: str, minute: int, last_seq: int
    ) -> list[TranscriptRow]:
        async with AsyncSession(self.engine) as db:
            chunks = list(
                await db.scalars(
                    select(TranscriptRow)
                    .where(
                        TranscriptRow.stream_id == stream,
                        TranscriptRow.capture_id == capture_id,
                        TranscriptRow.seq <= last_seq,
                        TranscriptRow.stream_time_start >= minute * MINUTE_SECONDS,
                    )
                    .order_by(TranscriptRow.seq)
                )
            )
        first = chunks[0].seq if chunks else last_seq
        require_seqs(chunks, first, last_seq, f"minute {minute}")
        if first > 0 and await get_chunk(self.engine, stream, capture_id, first - 1) is None:
            raise NotReadyError(f"minute {minute} may start at the missing seq {first - 1}")
        return chunks

    async def _has_note(self, stream: uuid.UUID, capture_id: str, range_start: float) -> bool:
        async with self.engine.connect() as conn:
            found = await conn.scalar(
                select(Summary.id).where(
                    Summary.stream_id == stream,
                    Summary.capture_id == capture_id,
                    Summary.level == SUMMARY_MINUTE,
                    Summary.range_start == range_start,
                )
            )
        return found is not None


async def consume_notes(
    redis: Redis, notes: MinuteNotes, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await consume_chunks_and_endings(
        redis,
        settings,
        stop,
        consumer,
        group=STAGE,
        on_chunk=notes.on_chunk,
        on_ended=notes.on_capture_ended,
    )
