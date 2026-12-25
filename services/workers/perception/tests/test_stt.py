import asyncio
import io
import json
import uuid
import wave
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
import structlog
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_contracts import Audio, MediaSegment, TranscriptChunk
from stakeout_perception.common import STAGE, StreamNotRegisteredError
from stakeout_perception.stt import (
    STT_ROLE,
    Transcriber,
    consume_segments,
)
from stakeout_shared.bus import CAPTURE_SEGMENT, PERCEPTION_TRANSCRIPT, consume, publish
from stakeout_shared.db import CaptureSession, Follow, ModelCall, Stream, Trigger, User
from stakeout_shared.db import TranscriptChunk as TranscriptRow
from stakeout_shared.models import Models, ModelUnavailableError
from stakeout_shared.models.base import (
    ProviderError,
    SpeechSegment,
    Transcription,
    Word,
    wav_seconds,
)
from stakeout_shared.models.config import load_models_file, resolve_roles
from stakeout_shared.redis import create_redis
from stakeout_shared.segments import MEDIA_SEGMENT, segment_message_id
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client, create_s3_client

pytestmark = pytest.mark.integration

STREAM_ID = "yt:abc123"
CAPTURE_ID = "cap-1"


def wav(seconds: float = 5.0) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16_000)
        w.writeframes(b"\0\0" * int(seconds * 16_000))
    return buffer.getvalue()


def speech(text: str) -> list[SpeechSegment]:
    return [SpeechSegment(text, no_speech_prob=0.05, avg_logprob=-0.2, compression_ratio=1.1)]


class FakeWhisper:
    def __init__(self) -> None:
        self.calls: list[tuple[bytes, str | None]] = []
        self.replies: dict[int, list[SpeechSegment] | Exception] = {}

    async def prepare(self, model: str) -> None:
        pass

    async def transcribe(
        self, model: str, wav: bytes, prompt: str | None, terms: Any = (), *, timed: bool = False
    ) -> Transcription:
        self.calls.append((wav, prompt))
        reply = self.replies.get(len(self.calls), speech(f" words of call {len(self.calls)}"))
        if isinstance(reply, Exception):
            raise reply
        return Transcription(reply, "en", 5.0)

    async def aclose(self) -> None:
        pass


class FakeDetector:
    def __init__(self) -> None:
        self.seconds = 5.0
        self.heard: list[int] = []

    def speech_seconds(self, samples: Any) -> float:
        self.heard.append(len(samples))
        return self.seconds


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


@pytest.fixture
async def s3(settings: Settings, bucket: str) -> AsyncIterator[S3Client]:
    async with create_s3_client(settings.storage) as client:
        yield client


@pytest.fixture
async def stream_pk(database: AsyncEngine) -> uuid.UUID:
    async with database.begin() as conn:
        pk = await conn.scalar(
            insert(Stream)
            .values(stream_id=STREAM_ID, platform="youtube", url="https://x", status="live")
            .returning(Stream.id)
        )
        assert isinstance(pk, uuid.UUID)
        await conn.execute(
            insert(CaptureSession).values(
                id=CAPTURE_ID, stream_id=pk, source="server", stream_time_offset=100.0
            )
        )
    return pk


@pytest.fixture
def whisper() -> FakeWhisper:
    return FakeWhisper()


@pytest.fixture
def detector() -> FakeDetector:
    return FakeDetector()


@pytest.fixture
def transcriber(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    stream_pk: uuid.UUID,
    whisper: FakeWhisper,
    detector: FakeDetector,
) -> Transcriber:
    models_file = load_models_file()
    chains = resolve_roles(models_file, "local", {}, [STT_ROLE])
    models = Models(chains, models_file, {"mlx": whisper}, database)
    return Transcriber(settings, database, redis, s3, models, detector.speech_seconds)


async def segment(
    s3: S3Client,
    bucket: str,
    seq: int,
    *,
    codec: str = "pcm_s16le",
    audio: bytes | None = None,
    stream_id: str = STREAM_ID,
) -> MediaSegment:
    key = f"live/{stream_id}/{CAPTURE_ID}/audio/{seq}.wav"
    body = audio or wav()
    await s3.put_object(Bucket=bucket, Key=key, Body=body)
    return MediaSegment(
        stream_id=stream_id,
        source="server",
        capture_id=CAPTURE_ID,
        seq=seq,
        stream_time=100.0 + seq * 5.0,
        wall_time=datetime.now(UTC),
        audio=Audio(uri=f"s3://{bucket}/{key}", codec=codec, sample_rate=16_000, duration=5.0),
    )


async def published(redis: Any) -> list[tuple[str, TranscriptChunk]]:
    return [
        (fields[b"id"].decode(), TranscriptChunk.model_validate(json.loads(fields[b"data"])))
        for _, fields in await redis.xrange(PERCEPTION_TRANSCRIPT)
    ]


async def rows(database: AsyncEngine) -> list[Any]:
    async with database.connect() as conn:
        return list((await conn.execute(select(TranscriptRow).order_by(TranscriptRow.seq))).all())


async def test_a_segment_becomes_a_stored_and_published_chunk(
    transcriber: Transcriber,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
    whisper: FakeWhisper,
) -> None:
    audio = wav(5.0)
    await transcriber.handle(await segment(s3, bucket, 0, audio=audio))

    assert whisper.calls == [(audio, None)]
    (row,) = await rows(database)
    assert (row.stream_id, row.capture_id, row.seq) == (stream_pk, CAPTURE_ID, 0)
    assert (row.stream_time_start, row.stream_time_end) == (100.0, 105.0)
    assert (row.text, row.has_speech, row.language) == ("words of call 1", True, "en")
    async with database.connect() as conn:
        call = (await conn.execute(select(ModelCall))).one()
    assert (row.model_call_id, call.stream_id, call.audio_seconds) == (call.id, stream_pk, 5.0)

    ((msg_id, chunk),) = await published(redis)
    assert msg_id == f"{STREAM_ID}:{CAPTURE_ID}:0:transcript"
    assert chunk.model_dump() == {
        "stream_id": STREAM_ID,
        "capture_id": CAPTURE_ID,
        "seq": 0,
        "stream_time_start": 100.0,
        "stream_time_end": 105.0,
        "text": "words of call 1",
        "has_speech": True,
        "language": "en",
        "created_at": row.created_at,
    }


async def test_a_redelivery_republishes_the_stored_row_without_a_model_call(
    transcriber: Transcriber,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    whisper: FakeWhisper,
) -> None:
    message = await segment(s3, bucket, 0)
    await transcriber.handle(message)
    await transcriber.handle(message)

    assert len(whisper.calls) == 1
    assert len(await rows(database)) == 1
    async with database.connect() as conn:
        assert len((await conn.execute(select(ModelCall))).all()) == 1
    (first_id, first), (second_id, second) = await published(redis)
    assert first_id == second_id
    assert first == second


async def test_the_previous_chunk_is_the_prompt(
    transcriber: Transcriber, s3: S3Client, bucket: str, whisper: FakeWhisper
) -> None:
    previous = ("lorem ipsum " * 30).strip()
    whisper.replies[1] = speech(" " + previous)
    await transcriber.handle(await segment(s3, bucket, 0))
    await transcriber.handle(await segment(s3, bucket, 1))
    prompt = whisper.calls[1][1]
    assert prompt is not None
    assert previous.endswith(" " + prompt)
    assert 190 <= len(prompt) <= 200


async def test_a_chunk_never_waits_for_the_previous_one(
    transcriber: Transcriber, database: AsyncEngine, s3: S3Client, bucket: str, whisper: FakeWhisper
) -> None:
    await transcriber.handle(await segment(s3, bucket, 4))
    assert whisper.calls[0][1] is None
    assert [row.seq for row in await rows(database)] == [4]


async def test_a_chunk_with_no_speech_is_stored_empty(
    transcriber: Transcriber,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    whisper: FakeWhisper,
) -> None:
    whisper.replies[1] = [SpeechSegment(" Thank you.", 0.92, -1.4, 0.6)]
    await transcriber.handle(await segment(s3, bucket, 0))
    await transcriber.handle(await segment(s3, bucket, 1))

    silent = (await rows(database))[0]
    assert (silent.text, silent.has_speech, silent.language) == ("", False, None)
    assert whisper.calls[1][1] is None
    (_, chunk), _ = await published(redis)
    assert (chunk.text, chunk.has_speech, chunk.language) == ("", False, None)


async def test_a_chunk_without_voice_skips_the_model_and_the_next_prompt(
    transcriber: Transcriber,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    whisper: FakeWhisper,
    detector: FakeDetector,
) -> None:
    detector.seconds = 0.4
    await transcriber.handle(await segment(s3, bucket, 0))
    detector.seconds = 0.5
    await transcriber.handle(await segment(s3, bucket, 1))

    assert detector.heard == [80_000, 80_000]
    assert whisper.calls == [(wav(), None)]
    silent, spoken = await rows(database)
    assert (silent.text, silent.has_speech, silent.language, silent.model_call_id) == (
        "",
        False,
        None,
        None,
    )
    assert (spoken.text, spoken.has_speech) == ("words of call 1", True)
    async with database.connect() as conn:
        assert len((await conn.execute(select(ModelCall))).all()) == 1
    (_, chunk), _ = await published(redis)
    assert (chunk.text, chunk.has_speech, chunk.language) == ("", False, None)


async def test_an_unknown_codec_is_logged_and_acked(
    transcriber: Transcriber,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    whisper: FakeWhisper,
) -> None:
    with structlog.testing.capture_logs() as logs:
        await transcriber.handle(await segment(s3, bucket, 0, codec="opus"))
    assert [e for e in logs if e["event"] == "bus.unknown_value"] == [
        {"event": "bus.unknown_value", "field": "audio", "value": "opus@16000", "log_level": "info"}
    ]
    assert whisper.calls == []
    assert await rows(database) == []
    assert await published(redis) == []


async def test_a_failed_model_call_leaves_nothing_for_a_retry_to_trip_over(
    transcriber: Transcriber,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    whisper: FakeWhisper,
) -> None:
    whisper.replies[1] = ProviderError("TimeoutError")
    message = await segment(s3, bucket, 0)
    with pytest.raises(ModelUnavailableError):
        await transcriber.handle(message)
    assert await rows(database) == []
    assert await published(redis) == []

    await transcriber.handle(message)
    assert [row.text for row in await rows(database)] == ["words of call 2"]


async def test_a_segment_for_an_unregistered_stream_fails(
    transcriber: Transcriber, s3: S3Client, bucket: str
) -> None:
    message = (await segment(s3, bucket, 0)).model_copy(update={"stream_id": "yt:nope"})
    with pytest.raises(StreamNotRegisteredError):
        await transcriber.handle(message)


async def test_a_duplicate_bus_message_is_transcribed_once(
    transcriber: Transcriber,
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    whisper: FakeWhisper,
) -> None:
    for seq in (0, 1):
        message = await segment(s3, bucket, seq)
        msg_id = segment_message_id(STREAM_ID, CAPTURE_ID, seq)
        for _ in range(2):
            await publish(redis, CAPTURE_SEGMENT, MEDIA_SEGMENT, msg_id, message, settings.bus)

    stop, done = asyncio.Event(), asyncio.Event()
    handled: list[int] = []

    async def handle(message: MediaSegment) -> None:
        await transcriber.handle(message)
        handled.append(message.seq)
        if len(handled) == 4:
            done.set()

    loop = asyncio.create_task(
        consume(
            redis,
            stage=STAGE,
            stream=CAPTURE_SEGMENT,
            group=STAGE,
            consumer="test",
            model=MediaSegment,
            handler=handle,
            bus=settings.bus,
            stop=stop,
        )
    )
    await asyncio.wait_for(done.wait(), 10)
    stop.set()
    await loop

    assert len(whisper.calls) == 2
    assert whisper.calls[1][1] == "words of call 1"
    assert [row.seq for row in await rows(database)] == [0, 1]
    ids = [msg_id for msg_id, _ in await published(redis)]
    assert ids == [f"{STREAM_ID}:{CAPTURE_ID}:{seq}:transcript" for seq in (0, 0, 1, 1)]
    assert await redis.xpending(CAPTURE_SEGMENT, STAGE) == {
        "pending": 0,
        "min": None,
        "max": None,
        "consumers": [],
    }


class SlowWhisper(FakeWhisper):
    def __init__(self) -> None:
        super().__init__()
        self.running = 0
        self.most_at_once = 0

    async def transcribe(
        self, model: str, wav: bytes, prompt: str | None, terms: Any = (), *, timed: bool = False
    ) -> Transcription:
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        await asyncio.sleep(0.1)
        self.running -= 1
        return await super().transcribe(model, wav, prompt)


async def test_streams_are_transcribed_in_parallel_each_in_order_and_once(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
    detector: FakeDetector,
) -> None:
    other = "yt:other"
    async with database.begin() as conn:
        await conn.execute(
            insert(Stream).values(
                stream_id=other, platform="youtube", url="https://y", status="live"
            )
        )
    whisper = SlowWhisper()
    models_file = load_models_file()
    models = Models(
        resolve_roles(models_file, "local", {}, [STT_ROLE]), models_file, {"mlx": whisper}, database
    )
    transcriber = Transcriber(settings, database, redis, s3, models, detector.speech_seconds)
    source: dict[bytes, tuple[str, int]] = {}
    for seq in range(4):
        for i, stream_id in enumerate((STREAM_ID, other)):
            audio = wav(5.0 - 0.01 * (seq * 2 + i))
            source[audio] = (stream_id, seq)
            message = await segment(s3, bucket, seq, audio=audio, stream_id=stream_id)
            msg_id = segment_message_id(stream_id, CAPTURE_ID, seq)
            for _ in range(2 if seq == 1 else 1):
                await publish(redis, CAPTURE_SEGMENT, MEDIA_SEGMENT, msg_id, message, settings.bus)

    stop = asyncio.Event()
    loop = asyncio.create_task(consume_segments(redis, transcriber, settings, stop, "test"))
    for _ in range(200):
        if len(await published(redis)) >= 10:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await loop

    calls = [(source[audio], prompt) for audio, prompt in whisper.calls]
    assert len(calls) == 8
    assert whisper.most_at_once == 2
    async with database.connect() as conn:
        stored = {
            (sid, seq): text
            for sid, seq, text in (
                await conn.execute(
                    select(Stream.stream_id, TranscriptRow.seq, TranscriptRow.text).join(
                        Stream, Stream.id == TranscriptRow.stream_id
                    )
                )
            ).all()
        }
    for stream_id in (STREAM_ID, other):
        ours = [(seq, prompt) for (sid, seq), prompt in calls if sid == stream_id]
        assert [seq for seq, _ in ours] == [0, 1, 2, 3]
        assert [prompt for _, prompt in ours] == [
            None,
            *(stored[(stream_id, seq)].strip() for seq in range(3)),
        ]
    assert len(await rows(database)) == 8
    assert (await redis.xpending(CAPTURE_SEGMENT, STAGE))["pending"] == 0


async def test_a_crash_mid_batch_neither_repeats_nor_skips_a_chunk(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
    detector: FakeDetector,
) -> None:
    whisper = SlowWhisper()
    models_file = load_models_file()
    models = Models(
        resolve_roles(models_file, "local", {}, [STT_ROLE]), models_file, {"mlx": whisper}, database
    )
    bus = settings.bus.model_copy(update={"claim_idle_seconds": 0.5})
    settings = settings.model_copy(update={"bus": bus})
    for seq in range(6):
        message = await segment(s3, bucket, seq)
        msg_id = segment_message_id(STREAM_ID, CAPTURE_ID, seq)
        await publish(redis, CAPTURE_SEGMENT, MEDIA_SEGMENT, msg_id, message, bus)

    class CrashesAfterStoring(Transcriber):
        async def handle(self, segment: MediaSegment) -> None:
            await super().handle(segment)
            if segment.seq == 2:
                crashed.set()
                await asyncio.Event().wait()

    crashed = asyncio.Event()
    first = CrashesAfterStoring(settings, database, redis, s3, models, detector.speech_seconds)
    loop = asyncio.create_task(consume_segments(redis, first, settings, asyncio.Event(), "c1"))
    await asyncio.wait_for(crashed.wait(), 10)
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)
    assert len(whisper.calls) == 3
    await asyncio.sleep(1)
    assert len(whisper.calls) == 3

    second = Transcriber(settings, database, redis, s3, models, detector.speech_seconds)
    stop = asyncio.Event()
    loop = asyncio.create_task(consume_segments(redis, second, settings, stop, "c2"))
    for _ in range(200):
        if (await redis.xpending(CAPTURE_SEGMENT, STAGE))["pending"] == 0:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await loop

    assert len(whisper.calls) == 6
    assert [row.seq for row in await rows(database)] == list(range(6))
    ids = [msg_id for msg_id, _ in await published(redis)]
    assert sorted(set(ids)) == sorted(
        f"{STREAM_ID}:{CAPTURE_ID}:{seq}:transcript" for seq in range(6)
    )


class HostedSpeech(FakeWhisper):
    """A provider that reads no prompt. Audio length tells the chunks apart."""

    uses_prompt = False

    def __init__(self, seqs: dict[bytes, int], delays: dict[int, float]) -> None:
        super().__init__()
        self.seqs = seqs
        self.delays = delays
        self.fail: dict[int, int] = {}
        self.running = 0
        self.most_at_once = 0
        self.asked: list[int] = []

    async def transcribe(
        self, model: str, wav: bytes, prompt: str | None, terms: Any = (), *, timed: bool = False
    ) -> Transcription:
        seq = self.seqs[wav]
        self.asked.append(seq)
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        try:
            await asyncio.sleep(self.delays.get(seq, 0.05))
        finally:
            self.running -= 1
        if self.fail.get(seq, 0) > 0:
            self.fail[seq] -= 1
            raise ProviderError("boom")
        return Transcription(speech(f" chunk {seq}"), "en", 5.0)


@pytest.mark.parametrize(("failures", "published_seqs"), [(1, range(6)), (100, (0, 1, 3, 4, 5))])
async def test_a_hosted_provider_gets_a_streams_chunks_together_and_publishes_them_in_order(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
    detector: FakeDetector,
    failures: int,
    published_seqs: Any,
) -> None:
    bus = settings.bus.model_copy(update={"claim_idle_seconds": 0.3, "max_deliveries": 3})
    settings = settings.model_copy(update={"bus": bus})
    seqs: dict[bytes, int] = {}
    for seq in range(6):
        audio = wav(5.0 - 0.01 * seq)
        seqs[audio] = seq
        message = await segment(s3, bucket, seq, audio=audio)
        msg_id = segment_message_id(STREAM_ID, CAPTURE_ID, seq)
        for _ in range(2 if seq == 5 else 1):
            await publish(redis, CAPTURE_SEGMENT, MEDIA_SEGMENT, msg_id, message, bus)

    hosted = HostedSpeech(seqs, delays={0: 0.4})
    hosted.fail[2] = failures
    models_file = load_models_file()
    models = Models(
        resolve_roles(models_file, "local", {}, [STT_ROLE]), models_file, {"mlx": hosted}, database
    )
    transcriber = Transcriber(settings, database, redis, s3, models, detector.speech_seconds)
    stop = asyncio.Event()
    loop = asyncio.create_task(consume_segments(redis, transcriber, settings, stop, "test"))
    for _ in range(200):
        # Publishing comes first: the group only exists once the consumer has started.
        if (
            len(await published(redis)) > len(published_seqs)
            and (await redis.xpending(CAPTURE_SEGMENT, STAGE))["pending"] == 0
        ):
            break
        await asyncio.sleep(0.05)
    stop.set()
    await loop

    assert hosted.most_at_once == 4
    assert hosted.asked.count(5) == 1
    chunks = [chunk.seq for _, chunk in await published(redis)]
    assert chunks == sorted(chunks)
    assert sorted(set(chunks)) == list(published_seqs)
    assert [row.seq for row in await rows(database)] == list(published_seqs)


class TimedSpeech(FakeWhisper):
    """A provider that times words and takes terms. Each call answers with the next word list,
    given as (text, seconds from the start of the segment it was asked about)."""

    uses_prompt = False
    word_times = True
    takes_terms = True

    def __init__(self, *replies: list[tuple[str, float]]) -> None:
        super().__init__()
        self.script = list(replies)
        self.heard: list[float] = []
        self.terms: list[tuple[str, ...]] = []

    async def transcribe(
        self, model: str, wav: bytes, prompt: str | None, terms: Any = (), *, timed: bool = False
    ) -> Transcription:
        seconds = wav_seconds(wav)
        self.heard.append(seconds)
        self.terms.append(tuple(terms))
        # Word times come back counted from the start of what was sent.
        lead = seconds - 5.0 if seconds > 5.0 else 0.0
        words = [Word(text, at + lead, at + lead + 0.2) for text, at in self.script.pop(0)]
        text = " ".join(word.text for word in words)
        segments = [SpeechSegment(text)] if text else []
        return Transcription(segments, "en", seconds, words=words)


def timed_transcriber(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    provider: TimedSpeech,
    detector: FakeDetector,
) -> Transcriber:
    models_file = load_models_file()
    chains = resolve_roles(models_file, "local", {}, [STT_ROLE])
    models = Models(chains, models_file, {"mlx": provider}, database)
    return Transcriber(settings, database, redis, s3, models, detector.speech_seconds)


async def test_a_word_cut_by_a_segment_boundary_is_reported_once_and_whole(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
    detector: FakeDetector,
) -> None:
    provider = TimedSpeech(
        [("the", 4.0), ("petrol", 4.5), ("subs", 4.9)],
        [("the", -1.0), ("petrol", -0.5), ("subsidy", 0.0), ("today", 1.0)],
    )
    transcriber = timed_transcriber(settings, database, redis, s3, provider, detector)
    await transcriber.handle(await segment(s3, bucket, 0))
    await transcriber.handle(await segment(s3, bucket, 1))

    assert provider.heard == [5.0, 6.5]
    assert [row.text for row in await rows(database)] == ["the", "petrol subsidy today"]
    assert [(c.stream_time_start, c.stream_time_end) for _, c in await published(redis)] == [
        (100.0, 105.0),
        (105.0, 110.0),
    ]


async def test_a_capture_s_short_last_segment_keeps_its_last_words(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
    detector: FakeDetector,
) -> None:
    provider = TimedSpeech([("goodbye", 2.9)])
    transcriber = timed_transcriber(settings, database, redis, s3, provider, detector)
    message = await segment(s3, bucket, 0, audio=wav(3.0))
    message = message.model_copy(
        update={"audio": message.audio.model_copy(update={"duration": 3.0})}
    )
    await transcriber.handle(message)
    assert [row.text for row in await rows(database)] == ["goodbye"]


@pytest.mark.parametrize("previous", [None, 3.0])
async def test_audio_that_does_not_end_where_the_segment_starts_is_not_joined_to_it(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
    detector: FakeDetector,
    previous: float | None,
) -> None:
    if previous:
        await segment(s3, bucket, 6, audio=wav(previous))
    provider = TimedSpeech([("alone", 0.0), ("later", 4.9)])
    transcriber = timed_transcriber(settings, database, redis, s3, provider, detector)
    await transcriber.handle(await segment(s3, bucket, 7))
    assert provider.heard == [5.0]
    assert [row.text for row in await rows(database)] == ["alone"]


async def test_words_held_over_are_heard_even_when_the_next_segment_is_silent(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
) -> None:
    class Quiet(FakeDetector):
        def __init__(self) -> None:
            super().__init__()
            self.replies = [5.0, 0.3, 0.3]

        def speech_seconds(self, samples: Any) -> float:
            self.heard.append(len(samples))
            return self.replies.pop(0)

    detector = Quiet()
    provider = TimedSpeech([("bye", 4.6)], [("bye", -0.4)])
    transcriber = timed_transcriber(settings, database, redis, s3, provider, detector)
    await transcriber.handle(await segment(s3, bucket, 0))
    await transcriber.handle(await segment(s3, bucket, 1))

    assert detector.heard == [80_000, 88_000, 8_000]
    assert [row.text for row in await rows(database)] == ["", "bye"]


async def test_a_backup_answer_is_cut_at_the_same_places_as_the_first_provider_s(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
    detector: FakeDetector,
) -> None:
    class FailsSecond(TimedSpeech):
        async def transcribe(
            self,
            model: str,
            wav: bytes,
            prompt: str | None,
            terms: Any = (),
            *,
            timed: bool = False,
        ) -> Transcription:
            if wav_seconds(wav) > 5.0 and not self.heard[1:]:
                self.heard.append(wav_seconds(wav))
                raise ProviderError("unavailable")
            return await super().transcribe(model, wav, prompt, terms, timed=timed)

    class Backup(TimedSpeech):
        word_times = False
        times_on_request = True
        prompts: tuple[str | None, ...] = ()

        async def transcribe(
            self,
            model: str,
            wav: bytes,
            prompt: str | None,
            terms: Any = (),
            *,
            timed: bool = False,
        ) -> Transcription:
            self.prompts += (prompt,)
            return await super().transcribe(model, wav, prompt, terms, timed=timed)

    first = FailsSecond(
        [("one", 1.0), ("cut", 4.7)],
        [("again", -0.5), ("three", 0.0), ("late", 4.8)],
    )
    backup = Backup([("cut", -0.3), ("two", 0.2), ("again", 4.6)])
    models_file = load_models_file()
    override = {"stt": "deepgram:nova-3,mlx:whisper-large-v3-turbo"}
    chains = resolve_roles(models_file, "local", override, [STT_ROLE])
    models = Models(chains, models_file, {"deepgram": first, "mlx": backup}, database)
    transcriber = Transcriber(settings, database, redis, s3, models, detector.speech_seconds)
    for seq in range(3):
        await transcriber.handle(await segment(s3, bucket, seq))

    assert backup.heard == [6.5] and backup.prompts == (None,)
    assert [row.text for row in await rows(database)] == ["one", "cut two", "again three"]


async def add_trigger(
    database: AsyncEngine, stream_pk: uuid.UUID, text: str, keywords: list[str], **values: Any
) -> None:
    async with database.begin() as conn:
        user = await conn.scalar(insert(User).values().returning(User.id))
        if values.pop("follows", True):
            await conn.execute(insert(Follow).values(user_id=user, stream_id=stream_pk))
        await conn.execute(
            insert(Trigger).values(
                user_id=user,
                stream_id=stream_pk,
                text=text,
                compiled={"mode": "mention", "keywords": keywords},
                compiler_version="v",
                kind="repeating",
                status=values.pop("status", "active"),
            )
        )


async def test_the_provider_is_told_the_names_followers_are_listening_for(
    settings: Settings,
    database: AsyncEngine,
    redis: Any,
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
    detector: FakeDetector,
) -> None:
    await add_trigger(
        database, stream_pk, "Tell me when they mention rate cuts", ["rate cuts", "interest"]
    )
    await add_trigger(database, stream_pk, "Ping me about Ada Obi", ["ada obi"], status="paused")
    await add_trigger(database, stream_pk, "Ping me about Ken Uba", ["ken uba"], follows=False)
    provider = TimedSpeech([], [], [])
    transcriber = timed_transcriber(settings, database, redis, s3, provider, detector)
    await transcriber.handle(await segment(s3, bucket, 0))
    await add_trigger(database, stream_pk, "Ping me about Zed", ["zed"])
    await transcriber.handle(await segment(s3, bucket, 1))
    transcriber._terms.clear()
    await transcriber.handle(await segment(s3, bucket, 2))

    assert provider.terms == [("rate cuts",), ("rate cuts",), ("rate cuts", "Zed")]
