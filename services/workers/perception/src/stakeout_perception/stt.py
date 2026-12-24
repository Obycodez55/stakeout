import asyncio
import math
import socket
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime

import numpy as np
import structlog
from botocore.exceptions import ClientError
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stakeout_contracts import MediaSegment
from stakeout_contracts import TranscriptChunk as TranscriptChunkMessage
from stakeout_perception.common import (
    CODEC,
    SAMPLE_RATE,
    STAGE,
    StreamNotRegisteredError,
    parse_s3_uri,
    pcm_samples,
)
from stakeout_perception.energy import EnergyMeter, consume_energy
from stakeout_perception.keyterms import keyterms
from stakeout_perception.vad import SpeechDetector
from stakeout_shared.bus import (
    CAPTURE_SEGMENT,
    PERCEPTION_TRANSCRIPT,
    consume,
    log_unknown_value,
    publish,
    stop_on_signals,
)
from stakeout_shared.db import (
    TRIGGER_ACTIVE,
    Follow,
    Stream,
    TranscriptChunk,
    Trigger,
    create_engine,
)
from stakeout_shared.models import Models, Transcript
from stakeout_shared.models.base import Word, wav_seconds, wav_tail
from stakeout_shared.redis import create_redis
from stakeout_shared.segments import audio_key
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client, create_s3_client

STT_ROLE = "stt"
TRANSCRIPT_CHUNK = "TranscriptChunk"
PROMPT_CHARS = 200
MIN_SPEECH_SECONDS = 0.5
MAX_IN_FLIGHT = 4
# For a provider that doesn't read the previous chunk's text, so chunks needn't wait for it.
PER_STREAM = 4
PARALLEL_IN_FLIGHT = 16
LAGGING_SECONDS = 15.0
SEGMENT_SECONDS = 5.0
# A word is often cut at the end of a segment, so a segment leaves the words of its last moments
# to the next one, which hears them again with the audio around them.
OVERLAP_SECONDS = 0.5
CONTEXT_SECONDS = 1.5
CARRIED_SPEECH_SECONDS = 0.1
TERMS_TTL_SECONDS = 60.0
SILENCE = Transcript(text="", has_speech=False, language=None, model_call_id=None)

log = structlog.get_logger("stakeout.perception.stt")


def transcript_message_id(stream_id: str, capture_id: str, seq: int) -> str:
    return f"{stream_id}:{capture_id}:{seq}:transcript"


def prompt_tail(text: str, limit: int = PROMPT_CHARS) -> str | None:
    text = text.strip()
    if len(text) <= limit:
        return text or None
    tail = text[-limit:]
    space = tail.find(" ")
    return tail[space + 1 :] if 0 <= space < len(tail) - 1 else tail


def owned_words(words: list[Word], duration: float, *, has_context: bool) -> list[Word]:
    """The words this segment reports, out of a transcription of it and the audio before it."""
    low = -OVERLAP_SECONDS if has_context else -math.inf
    # A short segment is its capture's last, so nothing comes after it to take its last words.
    high = duration - OVERLAP_SECONDS if duration >= SEGMENT_SECONDS else math.inf
    # By its start: a word near a cut is given the same start in both calls, but not the same end.
    return [word for word in words if low <= word.start < high]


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
        self._storing: dict[str, asyncio.Lock] = {}
        self._terms: dict[uuid.UUID, tuple[float, Sequence[str]]] = {}

    async def handle(self, segment: MediaSegment) -> None:
        await self.store(segment)
        await self.publish(segment)

    async def store(self, segment: MediaSegment) -> None:
        msg_id = transcript_message_id(segment.stream_id, segment.capture_id, segment.seq)
        # A message published twice can arrive while the first copy is still being transcribed.
        lock = self._storing.setdefault(msg_id, asyncio.Lock())
        try:
            async with lock:
                with structlog.contextvars.bound_contextvars(
                    capture_id=segment.capture_id, seq=segment.seq
                ):
                    stream_pk = await self._stream_pk(segment.stream_id)
                    if await self._stored(stream_pk, segment) is not None:
                        log.info("stt.already_transcribed")
                    elif (segment.audio.codec, segment.audio.sample_rate) != (CODEC, SAMPLE_RATE):
                        log_unknown_value(
                            "audio", f"{segment.audio.codec}@{segment.audio.sample_rate}"
                        )
                    else:
                        await self._transcribe(stream_pk, segment)
        finally:
            if not lock.locked():
                self._storing.pop(msg_id, None)

    async def publish(self, segment: MediaSegment) -> None:
        with structlog.contextvars.bound_contextvars(
            capture_id=segment.capture_id, seq=segment.seq
        ):
            row = await self._stored(await self._stream_pk(segment.stream_id), segment)
            if row is None:
                return
            await publish(
                self.redis,
                PERCEPTION_TRANSCRIPT,
                TRANSCRIPT_CHUNK,
                transcript_message_id(segment.stream_id, segment.capture_id, segment.seq),
                chunk_message(row, segment),
                self.settings.bus,
            )

    async def _audio(self, uri: str) -> bytes:
        bucket, key = parse_s3_uri(uri)
        response = await self.s3.get_object(Bucket=bucket, Key=key)
        async with response["Body"] as body:
            data: bytes = await body.read()
        return data

    async def _transcribe(self, stream_pk: uuid.UUID, segment: MediaSegment) -> None:
        wav = await self._audio(segment.audio.uri)
        timed = self.models.times_words(STT_ROLE)
        context = await self._context(segment) if timed else None
        samples = pcm_samples(wav)
        carried = False
        if context is None:
            speech = await asyncio.to_thread(self.speech_seconds, samples)
        else:
            overlap = pcm_samples(wav_tail(context, OVERLAP_SECONDS))
            speech = await asyncio.to_thread(
                self.speech_seconds, np.concatenate([overlap, samples])
            )
            # The previous segment left its last words here, too few to count as speech above.
            if speech < MIN_SPEECH_SECONDS:
                carried = (
                    await asyncio.to_thread(self.speech_seconds, overlap) >= CARRIED_SPEECH_SECONDS
                )
        prompt = None
        if speech < MIN_SPEECH_SECONDS and not carried:
            transcript = SILENCE
        else:
            # A backup that hears the context audio skips words when also given its text.
            prompt = None if timed else await self._previous_tail(stream_pk, segment)
            terms = await self._keyterms(stream_pk) if self.models.takes_terms(STT_ROLE) else ()
            transcript = await self.models.transcribe(
                STT_ROLE, wav, context=context, prompt=prompt, terms=terms, stream_id=stream_pk
            )
        if timed and transcript.words is not None:
            words = owned_words(
                transcript.words, segment.audio.duration, has_context=context is not None
            )
            text = " ".join(word.text for word in words)
            transcript = replace(
                transcript,
                text=text,
                has_speech=bool(text),
                language=transcript.language if text else None,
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
        lag = (datetime.now(UTC) - segment.wall_time).total_seconds()
        log.info(
            "stt.transcribed",
            has_speech=transcript.has_speech,
            speech_seconds=speech,
            prompted=prompt is not None,
            lag_seconds=round(lag, 2),
        )
        if lag > LAGGING_SECONDS:
            log.warning("stt.lagging", lag_seconds=round(lag, 1))

    async def _keyterms(self, stream_pk: uuid.UUID) -> Sequence[str]:
        cached = self._terms.get(stream_pk)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        async with self.engine.connect() as conn:
            title = await conn.scalar(select(Stream.title).where(Stream.id == stream_pk))
            rows = await conn.execute(
                select(Trigger.text, Trigger.compiled)
                .join(
                    Follow,
                    (Follow.user_id == Trigger.user_id) & (Follow.stream_id == Trigger.stream_id),
                )
                .where(Trigger.stream_id == stream_pk, Trigger.status == TRIGGER_ACTIVE)
                # So the cap drops the same terms on every refresh.
                .order_by(Trigger.created_at, Trigger.id)
            )
            terms = keyterms(title, [(row.text, row.compiled) for row in rows])
        self._terms[stream_pk] = (time.monotonic() + TERMS_TTL_SECONDS, terms)
        return terms

    async def _context(self, segment: MediaSegment) -> bytes | None:
        bucket, key = parse_s3_uri(segment.audio.uri)
        suffix = audio_key("", segment.seq)
        if segment.seq == 0 or not key.endswith(suffix):
            return None
        previous = audio_key(key.removesuffix(suffix), segment.seq - 1)
        try:
            wav = await self._audio(f"s3://{bucket}/{previous}")
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchKey":
                raise
            return None
        # Every segment but a capture's last is full length, so a full one ends where this starts.
        if wav_seconds(wav) != SEGMENT_SECONDS:
            return None
        return wav_tail(wav, CONTEXT_SECONDS)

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
    parallel = not transcriber.models.uses_prompt(STT_ROLE)
    await consume(
        redis,
        stage=STAGE,
        stream=CAPTURE_SEGMENT,
        group=STAGE,
        consumer=consumer,
        model=MediaSegment,
        handler=transcriber.store if parallel else transcriber.handle,
        then=transcriber.publish if parallel else None,
        bus=settings.bus,
        stop=stop,
        key=lambda segment: segment.stream_id,
        max_in_flight=PARALLEL_IN_FLIGHT if parallel else MAX_IN_FLIGHT,
        per_key=PER_STREAM if parallel else 1,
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
            meter = EnergyMeter(settings, engine, redis, s3)
            consumer = socket.gethostname()
            with stop_on_signals(stop):
                await asyncio.gather(
                    consume_segments(redis, transcriber, settings, stop, consumer),
                    consume_energy(redis, meter, settings, stop, consumer),
                )
    finally:
        await models.aclose()
        await redis.aclose()
        await engine.dispose()
