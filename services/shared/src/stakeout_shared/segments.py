import asyncio
import io
import uuid
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from redis.asyncio import Redis

from stakeout_contracts import Audio, CaptureEnded, Frame, MediaSegment
from stakeout_shared.bus import CAPTURE_ENDED, CAPTURE_SEGMENT, publish
from stakeout_shared.settings import BusSettings
from stakeout_shared.storage import S3Client

MEDIA_SEGMENT = "MediaSegment"
REPLAY_PREFIX = "replay:"
SAMPLE_RATE = 16_000
CHUNK_SECONDS = 5.0

log = structlog.get_logger("stakeout.segments")


@dataclass(frozen=True)
class SegmentFrame:
    stream_time: float
    reason: str
    jpeg: bytes


def replay_stream_id(set_name: str, run_id: str) -> str:
    return f"{REPLAY_PREFIX}{set_name}:{run_id}"


def raw_chat_key(stream_pk: uuid.UUID, minute: int) -> str:
    return f"live/{stream_pk}/chat/{minute}.jsonl"


def key_prefix(
    stream_id: str, source: str, capture_id: str, stream_pk: uuid.UUID | None = None
) -> str:
    if source in ("server", "extension"):
        if stream_pk is None:
            raise ValueError("live segments need the stream's database id")
        return f"live/{stream_pk}/{capture_id}"
    if source == "file":
        suffix = f":{capture_id}"
        if not (stream_id.startswith(REPLAY_PREFIX) and stream_id.endswith(suffix)):
            raise ValueError(
                f"file segments need stream_id 'replay:<set>:{capture_id}', got {stream_id!r}"
            )
        set_name = stream_id[len(REPLAY_PREFIX) : -len(suffix)]
        if not set_name:
            raise ValueError(f"stream_id {stream_id!r} has no set name")
        return f"replay/{set_name}/{capture_id}"
    raise ValueError(f"no object key prefix for source {source!r}")


def audio_key(prefix: str, seq: int) -> str:
    return f"{prefix}/audio/{seq}.wav"


def frame_key(prefix: str, stream_time: float) -> str:
    return f"{prefix}/frames/{round(stream_time * 1000)}.jpg"


def segment_message_id(stream_id: str, capture_id: str, seq: int) -> str:
    return f"{stream_id}:{capture_id}:{seq}"


def wav_audio(uri: str, data: bytes) -> Audio:
    with wave.open(io.BytesIO(data), "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ValueError("audio must be 16-bit mono PCM WAV")
        return Audio(
            uri=uri,
            codec="pcm_s16le",
            sample_rate=w.getframerate(),
            duration=w.getnframes() / w.getframerate(),
        )


def wav_bytes(pcm: bytes) -> bytes:
    """16 kHz 16-bit mono PCM as the WAV file consumers read."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buffer.getvalue()


def ended_message_id(stream_id: str, capture_id: str) -> str:
    return f"{stream_id}:{capture_id}:ended"


async def publish_capture_ended(
    redis: Redis,
    bus: BusSettings,
    *,
    stream_id: str,
    capture_id: str,
    last_seq: int | None,
    reason: str,
) -> None:
    await publish(
        redis,
        CAPTURE_ENDED,
        "CaptureEnded",
        ended_message_id(stream_id, capture_id),
        CaptureEnded(stream_id=stream_id, capture_id=capture_id, last_seq=last_seq, reason=reason),
        bus,
    )


async def publish_segment(
    redis: Redis,
    s3: S3Client,
    *,
    bucket: str,
    bus: BusSettings,
    stream_id: str,
    source: str,
    capture_id: str,
    seq: int,
    stream_time: float,
    audio: bytes,
    frames: Sequence[SegmentFrame] = (),
    stream_pk: uuid.UUID | None = None,
) -> MediaSegment:
    with structlog.contextvars.bound_contextvars(
        stream_id=stream_id, capture_id=capture_id, seq=seq
    ):
        prefix = key_prefix(stream_id, source, capture_id, stream_pk)
        a_key = audio_key(prefix, seq)
        segment_audio = wav_audio(f"s3://{bucket}/{a_key}", audio)
        uploads = [(a_key, audio, "audio/wav")]
        segment_frames: list[Frame] = []
        for frame in frames:
            f_key = frame_key(prefix, frame.stream_time)
            uploads.append((f_key, frame.jpeg, "image/jpeg"))
            segment_frames.append(
                Frame(
                    uri=f"s3://{bucket}/{f_key}",
                    stream_time=frame.stream_time,
                    reason=frame.reason,
                )
            )
        await asyncio.gather(
            *(
                s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type)
                for key, body, content_type in uploads
            )
        )
        segment = MediaSegment(
            stream_id=stream_id,
            source=source,
            capture_id=capture_id,
            seq=seq,
            stream_time=stream_time,
            wall_time=datetime.now(UTC),
            audio=segment_audio,
            frames=segment_frames or None,
        )
        await publish(
            redis,
            CAPTURE_SEGMENT,
            MEDIA_SEGMENT,
            segment_message_id(stream_id, capture_id, seq),
            segment,
            bus,
        )
        log.info("segment.published", frames=len(segment_frames))
        return segment
