import asyncio
import io
import socket
import time
import uuid
import wave
from collections.abc import Callable
from datetime import UTC, datetime

import numpy as np
import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import MediaSegment
from stakeout_contracts import TranscriptChunk as TranscriptChunkMessage
from stakeout_perception.vad import SpeechDetector
from stakeout_shared.bus import (
    CAPTURE_SEGMENT,
    PERCEPTION_TRANSCRIPT,
    consume,
    log_unknown_value,
    publish,
    stop_on_signals,
)
from stakeout_shared.db import Stream, TranscriptChunk, create_engine
from stakeout_shared.models import Models, Transcript
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client, create_s3_client

STAGE = "perception"
STT_ROLE = "stt"
TRANSCRIPT_CHUNK = "TranscriptChunk"
PROMPT_CHARS = 200
CODEC = "pcm_s16le"
SAMPLE_RATE = 16_000
MIN_SPEECH_SECONDS = 0.5
MAX_IN_FLIGHT = 4
LAGGING_SECONDS = 15.0
SILENCE = Transcript(text="", has_speech=False, language=None, model_call_id=None)

log = structlog.get_logger("stakeout.perception.stt")


class StreamNotRegisteredError(Exception):
    pass


def transcript_message_id(stream_id: str, capture_id: str, seq: int) -> str:
    return f"{stream_id}:{capture_id}:{seq}:transcript"


def prompt_tail(text: str, limit: int = PROMPT_CHARS) -> str | None:
    text = text.strip()
    if len(text) <= limit:
        return text or None
    tail = text[-limit:]
    space = tail.find(" ")
    return tail[space + 1 :] if 0 <= space < len(tail) - 1 else tail


def parse_s3_uri(uri: str) -> tuple[str, str]:
    bucket, _, key = uri.removeprefix("s3://").partition("/")
    if not uri.startswith("s3://") or not bucket or not key:
        raise ValueError(f"{uri!r} isn't an s3://bucket/key uri")
    return bucket, key


def pcm_samples(wav_bytes: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(wav_bytes)) as w:
        frames = w.readframes(w.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768


def chunk_message(row: TranscriptChunk, segment: MediaSegment) -> TranscriptChunkMessage:
    return TranscriptChunkMessage(
        stream_id=segment.stream_id,
        capture_id=row.capture_id,
        seq=row.seq,
        stream_time_start=row.stream_time_start,
        stream_time_end=row.stream_time_end,
        text=row.text,
        has_speech=row.has_speech,
        language=row.language,
        created_at=row.created_at,
    )


class Transcriber:
    def __init__(
        self,
        settings: Settings,
        engine: AsyncEngine,
        redis: Redis,
        s3: S3Client,
        models: Models,
        speech_seconds: Callable[[np.ndarray], float],
    ) -> None:
        self.settings = settings
        self.engine = engine
        self.redis = redis
        self.s3 = s3
        self.models = models
        self.speech_seconds = speech_seconds

    async def handle(self, segment: MediaSegment) -> None:
        with structlog.contextvars.bound_contextvars(
            capture_id=segment.capture_id, seq=segment.seq
        ):
            stream_pk = await self._stream_pk(segment.stream_id)
            row = await self._stored(stream_pk, segment)
            if row is None:
                if (segment.audio.codec, segment.audio.sample_rate) != (CODEC, SAMPLE_RATE):
                    log_unknown_value("audio", f"{segment.audio.codec}@{segment.audio.sample_rate}")
                    return
                row = await self._transcribe(stream_pk, segment)
            else:
                log.info("stt.already_transcribed")
            await publish(
                self.redis,
                PERCEPTION_TRANSCRIPT,
                TRANSCRIPT_CHUNK,
                transcript_message_id(segment.stream_id, segment.capture_id, segment.seq),
                chunk_message(row, segment),
                self.settings.bus,
            )

    async def _transcribe(self, stream_pk: uuid.UUID, segment: MediaSegment) -> TranscriptChunk:
        bucket, key = parse_s3_uri(segment.audio.uri)
        response = await self.s3.get_object(Bucket=bucket, Key=key)
        async with response["Body"] as body:
            wav = await body.read()
        speech = await asyncio.to_thread(self.speech_seconds, pcm_samples(wav))
        prompt = None
        if speech < MIN_SPEECH_SECONDS:
            transcript = SILENCE
        else:
            prompt = await self._previous_tail(stream_pk, segment)
            transcript = await self.models.transcribe(
                STT_ROLE, wav, prompt=prompt, stream_id=stream_pk
            )
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(TranscriptChunk)
                .values(
                    stream_id=stream_pk,
                    capture_id=segment.capture_id,
                    seq=segment.seq,
                    stream_time_start=segment.stream_time,
                    stream_time_end=segment.stream_time + segment.audio.duration,
                    text=transcript.text,
                    has_speech=transcript.has_speech,
                    language=transcript.language,
                    model_call_id=transcript.model_call_id,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        TranscriptChunk.stream_id,
                        TranscriptChunk.capture_id,
                        TranscriptChunk.seq,
                    ]
                )
            )
        row = await self._stored(stream_pk, segment)
        assert row is not None
        lag = (datetime.now(UTC) - segment.wall_time).total_seconds()
        log.info(
            "stt.transcribed",
            has_speech=row.has_speech,
            speech_seconds=speech,
            prompted=prompt is not None,
            lag_seconds=round(lag, 2),
        )
        if lag > LAGGING_SECONDS:
            log.warning("stt.lagging", lag_seconds=round(lag, 1))
        return row

    async def _stream_pk(self, stream_id: str) -> uuid.UUID:
        async with self.engine.connect() as conn:
            pk = await conn.scalar(select(Stream.id).where(Stream.stream_id == stream_id))
        if pk is None:
            raise StreamNotRegisteredError(f"stream {stream_id!r} has no streams row")
        return pk

    async def _stored(self, stream_pk: uuid.UUID, segment: MediaSegment) -> TranscriptChunk | None:
        return await self._chunk(stream_pk, segment.capture_id, segment.seq)

    async def _previous_tail(self, stream_pk: uuid.UUID, segment: MediaSegment) -> str | None:
        if segment.seq == 0:
            return None
        previous = await self._chunk(stream_pk, segment.capture_id, segment.seq - 1)
        return prompt_tail(previous.text) if previous else None

    async def _chunk(
        self, stream_pk: uuid.UUID, capture_id: str, seq: int
    ) -> TranscriptChunk | None:
        async with AsyncSession(self.engine) as db:
            return await db.scalar(
                select(TranscriptChunk).where(
                    TranscriptChunk.stream_id == stream_pk,
                    TranscriptChunk.capture_id == capture_id,
                    TranscriptChunk.seq == seq,
                )
            )


async def consume_segments(
    redis: Redis, transcriber: Transcriber, settings: Settings, stop: asyncio.Event, consumer: str
) -> None:
    await consume(
        redis,
        stage=STAGE,
        stream=CAPTURE_SEGMENT,
        group=STAGE,
        consumer=consumer,
        model=MediaSegment,
        handler=transcriber.handle,
        bus=settings.bus,
        stop=stop,
        key=lambda segment: segment.stream_id,
        max_in_flight=MAX_IN_FLIGHT,
    )


async def run_worker(settings: Settings) -> None:
    stop = asyncio.Event()
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    models = Models.from_settings(settings.models, engine, roles=[STT_ROLE])
    try:
        started = time.monotonic()
        await models.prepare(STT_ROLE)
        log.info("stt.ready", prepare_ms=round((time.monotonic() - started) * 1000))
        async with create_s3_client(settings.storage) as s3:
            transcriber = Transcriber(
                settings, engine, redis, s3, models, SpeechDetector().speech_seconds
            )
            with stop_on_signals(stop):
                await consume_segments(redis, transcriber, settings, stop, socket.gethostname())
    finally:
        await models.aclose()
        await redis.aclose()
        await engine.dispose()
