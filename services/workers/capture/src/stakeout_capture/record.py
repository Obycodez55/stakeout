import asyncio
import io
import shutil
import tempfile
import uuid
import wave
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from botocore.exceptions import ClientError
from sqlalchemy import select

from stakeout_capture.chat import ChatLine, parse_raw_lines, shift_chat, write_chat
from stakeout_capture.pipeline import CHUNK_SECONDS, FRAME_INTERVAL_MS
from stakeout_contracts import MediaSegment
from stakeout_shared.bus import CAPTURE_SEGMENT, read_history
from stakeout_shared.db import CaptureSession, Stream, create_engine
from stakeout_shared.redis import create_redis
from stakeout_shared.replays import (
    MANIFEST_NAME,
    AudioInfo,
    BuildParameters,
    FrameEntry,
    Provenance,
    ReplayManifest,
    audio_file,
    frame_file,
    sha256_file,
    write_manifest,
)
from stakeout_shared.segments import raw_chat_key
from stakeout_shared.settings import Settings
from stakeout_shared.storage import NOT_FOUND_CODES, S3Client, create_s3_client

DOWNLOAD_CONCURRENCY = 16
CHAT_MINUTE_SECONDS = 60
STREAM_TIME_TOLERANCE = 0.001


class RecordError(RuntimeError):
    pass


@dataclass(frozen=True)
class SessionInfo:
    id: str
    last_seq: int | None
    ended: bool
    tool_versions: Mapping[str, str] | None


@dataclass(frozen=True)
class StreamInfo:
    stream_id: str
    url: str
    anchored: bool
    platform: str
    title: str | None = None


@dataclass(frozen=True)
class ChunkAudio:
    sample_rate: int
    samples: int


def choose_session(sessions: Sequence[SessionInfo], capture_id: str | None) -> SessionInfo:
    if capture_id is not None:
        for session in sessions:
            if session.id == capture_id:
                return session
        raise RecordError(f"capture session {capture_id!r} doesn't belong to this stream")
    if not sessions:
        raise RecordError("this stream has no capture sessions")
    return max(sessions, key=lambda s: -1 if s.last_seq is None else s.last_seq)


def session_segments(
    segments: Iterable[MediaSegment], stream_id: str, capture_id: str
) -> list[MediaSegment]:
    by_seq: dict[int, MediaSegment] = {}
    for segment in segments:
        if segment.stream_id == stream_id and segment.capture_id == capture_id:
            by_seq.setdefault(segment.seq, segment)
    return [by_seq[seq] for seq in sorted(by_seq)]


def check_segments(segments: Sequence[MediaSegment], session: SessionInfo) -> None:
    if not segments:
        raise RecordError(
            f"no segments for capture session {session.id!r} in bus history; it is older than "
            "the bus retention window or never published"
        )
    seqs = [s.seq for s in segments]
    if seqs[0] != 0:
        raise RecordError(
            f"segments 0-{seqs[0] - 1} of capture session {session.id!r} are no longer in bus "
            "history (trimmed by bus retention)"
        )
    missing = sorted(set(range(seqs[-1] + 1)) - set(seqs))
    if missing:
        raise RecordError(
            f"capture session {session.id!r} is missing {len(missing)} segments from bus "
            f"history (first: seq {missing[0]})"
        )
    if session.ended and session.last_seq is not None and seqs[-1] < session.last_seq:
        raise RecordError(
            f"capture session {session.id!r} ended at seq {session.last_seq} but bus history "
            f"only goes to seq {seqs[-1]}"
        )
    start = segments[0].stream_time
    for segment in segments:
        expected = start + segment.seq * CHUNK_SECONDS
        if abs(segment.stream_time - expected) > STREAM_TIME_TOLERANCE:
            raise RecordError(
                f"segment {segment.seq} is at stream_time {segment.stream_time}, expected "
                f"{expected}; the session's chunks aren't contiguous"
            )


def read_wav(data: bytes) -> ChunkAudio:
    with wave.open(io.BytesIO(data), "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise RecordError("audio chunk isn't 16-bit mono PCM WAV")
        return ChunkAudio(sample_rate=w.getframerate(), samples=w.getnframes())


def audio_info(chunks: Sequence[ChunkAudio]) -> AudioInfo:
    sample_rate = chunks[0].sample_rate
    chunk_samples = round(CHUNK_SECONDS * sample_rate)
    for seq, chunk in enumerate(chunks):
        if chunk.sample_rate != sample_rate:
            raise RecordError(f"audio chunk {seq} is {chunk.sample_rate} Hz, not {sample_rate}")
        last = seq == len(chunks) - 1
        if chunk.samples != chunk_samples and not (last and 0 < chunk.samples < chunk_samples):
            raise RecordError(
                f"audio chunk {seq} has {chunk.samples} samples, expected {chunk_samples}"
            )
    return AudioInfo(
        sample_rate=sample_rate,
        chunk_seconds=CHUNK_SECONDS,
        chunk_count=len(chunks),
        total_samples=sum(chunk.samples for chunk in chunks),
    )


def relative_frames(segments: Sequence[MediaSegment]) -> list[tuple[int, str, str]]:
    start = segments[0].stream_time
    return [
        (round((frame.stream_time - start) * 1000), frame.reason, frame.uri)
        for segment in segments
        for frame in segment.frames or []
    ]


def provenance(
    url: str,
    origin_stream_id: str,
    first_stream_time: float,
    duration: float,
    session: SessionInfo,
    *,
    anchored: bool = True,
    title: str | None = None,
) -> Provenance:
    versions = session.tool_versions or {}
    return Provenance(
        origin=url,
        start_offset=first_stream_time if anchored else None,
        end_offset=first_stream_time + duration,
        origin_stream_id=origin_stream_id,
        ffmpeg_version=versions.get("ffmpeg", "unknown"),
        yt_dlp_version=versions.get("yt-dlp"),
        streamlink_version=versions.get("streamlink"),
        title=title,
    )


def split_s3_uri(uri: str) -> tuple[str, str]:
    bucket, sep, key = uri.removeprefix("s3://").partition("/")
    if not uri.startswith("s3://") or not sep or not bucket or not key:
        raise RecordError(f"not an s3:// object uri: {uri!r}")
    return bucket, key


async def _sessions(
    settings: Settings, stream_pk: uuid.UUID
) -> tuple[StreamInfo, list[SessionInfo]]:
    engine = create_engine(settings.database)
    try:
        async with engine.connect() as conn:
            query = select(
                Stream.stream_id,
                Stream.url,
                Stream.broadcast_started_at.is_not(None),
                Stream.platform,
                Stream.title,
            ).where(Stream.id == stream_pk)
            row = (await conn.execute(query)).first()
            if row is None:
                raise RecordError(f"no stream with id {stream_pk}")
            stream = StreamInfo(row[0], row[1], row[2], row[3], row[4])
            rows = await conn.execute(
                select(CaptureSession)
                .where(CaptureSession.stream_id == stream_pk)
                .order_by(CaptureSession.started_at)
            )
            sessions = [
                SessionInfo(
                    id=row.id,
                    last_seq=row.last_seq,
                    ended=row.ended_at is not None,
                    tool_versions=row.tool_versions,
                )
                for row in rows
            ]
    finally:
        await engine.dispose()
    return stream, sessions


def _write(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)


async def _download(s3: S3Client, uri: str, dest: Path, limit: asyncio.Semaphore) -> bytes:
    bucket, key = split_s3_uri(uri)
    async with limit:
        try:
            response = await s3.get_object(Bucket=bucket, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in NOT_FOUND_CODES | {"NoSuchKey"}:
                raise RecordError(f"{uri} is no longer in storage (media expired)") from exc
            raise
        async with response["Body"] as body:
            data: bytes = await body.read()
    await asyncio.to_thread(_write, dest, data)
    return data


async def _download_chunk(
    s3: S3Client, segment: MediaSegment, staging: Path, limit: asyncio.Semaphore
) -> ChunkAudio:
    dest = staging / audio_file(segment.seq)
    return read_wav(await _download(s3, segment.audio.uri, dest, limit))


async def _download_chat_minute(
    s3: S3Client, bucket: str, stream_pk: uuid.UUID, minute: int, limit: asyncio.Semaphore
) -> list[ChatLine] | None:
    async with limit:
        try:
            response = await s3.get_object(Bucket=bucket, Key=raw_chat_key(stream_pk, minute))
        except ClientError as exc:
            if exc.response["Error"]["Code"] in NOT_FOUND_CODES | {"NoSuchKey"}:
                return None
            raise
        async with response["Body"] as body:
            text = (await body.read()).decode()
    return parse_raw_lines(text)


async def _download_chat(
    s3: S3Client,
    bucket: str,
    stream_pk: uuid.UUID,
    start: float,
    duration: float,
    limit: asyncio.Semaphore,
) -> list[ChatLine] | None:
    first = int(start // CHAT_MINUTE_SECONDS)
    last = int((start + duration) // CHAT_MINUTE_SECONDS)
    minutes = await asyncio.gather(
        *(_download_chat_minute(s3, bucket, stream_pk, m, limit) for m in range(first, last + 1))
    )
    found = [lines for lines in minutes if lines is not None]
    if not found:
        return None
    return shift_chat((line for lines in found for line in lines), start, duration)


def _staging_dir(replays_dir: Path, name: str) -> Path:
    replays_dir.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(dir=replays_dir, prefix=f".{name}-"))


def _finish_set(
    staging: Path,
    set_dir: Path,
    name: str,
    audio: AudioInfo,
    frames: Sequence[tuple[int, str, str]],
    origin: Provenance,
    chat: tuple[str, Sequence[ChatLine]] | None = None,
) -> None:
    chat_info = write_chat(staging, *chat) if chat is not None else None
    files = [audio_file(seq) for seq in range(audio.chunk_count)]
    files += [frame_file(ms) for ms, _, _ in frames]
    write_manifest(
        staging,
        ReplayManifest(
            name=name,
            duration=audio.total_samples / audio.sample_rate,
            audio=audio,
            frames=[
                FrameEntry(stream_time=ms / 1000, reason=reason, file=frame_file(ms))
                for ms, reason, _ in frames
            ],
            sha256={rel: sha256_file(staging / rel) for rel in files},
            provenance=origin,
            build=BuildParameters(scheduled_interval=FRAME_INTERVAL_MS / 1000),
            chat=chat_info,
        ),
    )
    shutil.rmtree(set_dir, ignore_errors=True)
    staging.rename(set_dir)


async def record_replay_set(
    settings: Settings,
    stream_pk: uuid.UUID,
    name: str,
    replays_dir: Path,
    *,
    capture_id: str | None = None,
    force: bool = False,
) -> Path:
    set_dir = replays_dir / name
    if (set_dir / MANIFEST_NAME).exists() and not force:
        raise RecordError(
            f"replay set {name!r} already exists at {set_dir}; pass --force to replace it"
        )
    stream, sessions = await _sessions(settings, stream_pk)
    session = choose_session(sessions, capture_id)
    redis = create_redis(settings.redis)
    try:
        segments = session_segments(
            await read_history(redis, CAPTURE_SEGMENT, MediaSegment), stream.stream_id, session.id
        )
    finally:
        await redis.aclose()
    check_segments(segments, session)
    frames = relative_frames(segments)

    staging = await asyncio.to_thread(_staging_dir, replays_dir, name)
    try:
        limit = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
        async with create_s3_client(settings.storage) as s3:
            chunks = await asyncio.gather(
                *(_download_chunk(s3, seg, staging, limit) for seg in segments)
            )
            await asyncio.gather(
                *(_download(s3, uri, staging / frame_file(ms), limit) for ms, _, uri in frames)
            )
            audio = audio_info(chunks)
            duration = audio.total_samples / audio.sample_rate
            chat_lines = await _download_chat(
                s3, settings.storage.bucket, stream_pk, segments[0].stream_time, duration, limit
            )
        origin = provenance(
            stream.url,
            stream.stream_id,
            segments[0].stream_time,
            duration,
            session,
            anchored=stream.anchored,
            title=stream.title,
        )
        chat = None if chat_lines is None else (stream.platform, chat_lines)
        await asyncio.to_thread(_finish_set, staging, set_dir, name, audio, frames, origin, chat)
    finally:
        await asyncio.to_thread(shutil.rmtree, staging, True)
    return set_dir
