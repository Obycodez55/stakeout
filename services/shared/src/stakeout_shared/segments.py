import asyncio
import io
import uuid
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from redis.asyncio import Redis

from stakeout_contracts import Audio, Frame, MediaSegment
from stakeout_shared.bus import CAPTURE_SEGMENT, publish
from stakeout_shared.settings import BusSettings
from stakeout_shared.storage import S3Client

MEDIA_SEGMENT = "MediaSegment"
REPLAY_PREFIX = "replay:"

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
    if source == "server":
        if stream_pk is None:
            raise ValueError("server segments need the stream's database id")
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
