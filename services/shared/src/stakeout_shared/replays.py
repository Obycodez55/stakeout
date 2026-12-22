import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from botocore.exceptions import ClientError
from pydantic import BaseModel

from stakeout_shared.storage import NOT_FOUND_CODES, S3Client

FORMAT_VERSION = 1
MANIFEST_NAME = "manifest.json"
CHAT_FILE = "media/chat.jsonl"
TRANSFER_CONCURRENCY = 8
_SET_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")


class UnsupportedFormatVersionError(ValueError):
    pass


class ReplayTransferError(Exception):
    pass


def check_set_name(name: str) -> str:
    if not _SET_NAME.fullmatch(name):
        raise ValueError(f"{name!r} is not a replay set name: use letters, digits, '-' and '_'")
    return name


class AudioInfo(BaseModel):
    codec: str = "pcm_s16le"
    sample_rate: int = 16000
    chunk_seconds: float = 5.0
    chunk_count: int
    total_samples: int

    @property
    def chunk_samples(self) -> int:
        return round(self.chunk_seconds * self.sample_rate)

    def chunk_sample_count(self, seq: int) -> int:
        return min(self.chunk_samples, self.total_samples - seq * self.chunk_samples)

    def chunk_duration(self, seq: int) -> float:
        return self.chunk_sample_count(seq) / self.sample_rate

    def chunk_stream_time(self, seq: int) -> float:
        return seq * self.chunk_seconds


class FrameEntry(BaseModel):
    stream_time: float
    reason: str
    file: str


class Provenance(BaseModel):
    origin: str
    start_offset: float | None = 0.0
    end_offset: float
    origin_stream_id: str | None = None
    ffmpeg_version: str
    yt_dlp_version: str | None = None
    streamlink_version: str | None = None
    title: str | None = None


class BuildParameters(BaseModel):
    scene_threshold: float | None = None
    min_frame_gap: float | None = None
    scheduled_interval: float


class ChatInfo(BaseModel):
    platform: str
    message_count: int
    sha256: str


class ReplayManifest(BaseModel):
    format_version: int = FORMAT_VERSION
    name: str
    duration: float
    audio: AudioInfo
    frames: list[FrameEntry]
    sha256: dict[str, str]
    provenance: Provenance
    build: BuildParameters
    chat: ChatInfo | None = None


def audio_file(seq: int) -> str:
    return f"media/audio/{seq:06d}.wav"


def frame_file(stream_time_ms: int) -> str:
    return f"media/frames/{stream_time_ms}.jpg"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def write_manifest(set_dir: Path, manifest: ReplayManifest) -> None:
    set_dir.mkdir(parents=True, exist_ok=True)
    text = manifest.model_dump_json(indent=2) + "\n"
    (set_dir / MANIFEST_NAME).write_text(text, encoding="utf-8")


def read_manifest(set_dir: Path) -> ReplayManifest:
    raw = json.loads((set_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    version = raw.get("format_version")
    if not isinstance(version, int):
        raise ValueError(f"{set_dir / MANIFEST_NAME}: missing integer format_version")
    if version > FORMAT_VERSION:
        raise UnsupportedFormatVersionError(
            f"replay set {set_dir.name!r} has format_version {version}, but this code reads up "
            f"to {FORMAT_VERSION}; upgrade Stakeout to read it"
        )
    return ReplayManifest.model_validate(raw)


@dataclass(frozen=True)
class MediaCheck:
    missing: list[str]
    changed: list[str]


def verify_media(set_dir: Path, manifest: ReplayManifest) -> MediaCheck:
    check = MediaCheck(missing=[], changed=[])
    for rel, expected in manifest.sha256.items():
        path = set_dir / rel
        if not path.is_file():
            check.missing.append(rel)
        elif sha256_file(path) != expected:
            check.changed.append(rel)
    return check


def _media_files(manifest: ReplayManifest) -> dict[str, str]:
    files = dict(manifest.sha256)
    if manifest.chat is not None:
        files[CHAT_FILE] = manifest.chat.sha256
    for rel in files:
        parts = PurePosixPath(rel).parts
        if len(parts) < 2 or parts[0] != "media" or ".." in parts:
            raise ReplayTransferError(f"the manifest lists {rel!r}, which is outside media/")
    return files


def _matches(path: Path, expected: str) -> bool:
    return path.is_file() and sha256_file(path) == expected


def _listing(problem: str, rels: list[str]) -> str:
    shown = ", ".join(sorted(rels)[:10])
    more = f" and {len(rels) - 10} more" if len(rels) > 10 else ""
    return f"{problem}: {shown}{more}"


async def push_media(client: S3Client, bucket: str, set_dir: Path, manifest: ReplayManifest) -> int:
    files = _media_files(manifest)
    bad = [rel for rel, expected in files.items() if not _matches(set_dir / rel, expected)]
    if bad:
        raise ReplayTransferError(
            _listing("nothing uploaded; missing or different from the manifest", bad)
        )
    slots = asyncio.Semaphore(TRANSFER_CONCURRENCY)

    async def upload(rel: str) -> None:
        async with slots:
            data = (set_dir / rel).read_bytes()
            await client.put_object(Bucket=bucket, Key=f"{set_dir.name}/{rel}", Body=data)

    await asyncio.gather(*(upload(rel) for rel in files))
    return len(files)


async def pull_media(client: S3Client, bucket: str, set_dir: Path, manifest: ReplayManifest) -> int:
    files = _media_files(manifest)
    wanted = {
        rel: expected for rel, expected in files.items() if not _matches(set_dir / rel, expected)
    }
    slots = asyncio.Semaphore(TRANSFER_CONCURRENCY)
    missing: list[str] = []
    changed: list[str] = []

    async def download(rel: str, expected: str) -> None:
        async with slots:
            try:
                response = await client.get_object(Bucket=bucket, Key=f"{set_dir.name}/{rel}")
            except ClientError as exc:
                if exc.response["Error"]["Code"] not in {*NOT_FOUND_CODES, "NoSuchKey"}:
                    raise
                missing.append(rel)
                return
            async with response["Body"] as body:
                data = await body.read()
            if hashlib.sha256(data).hexdigest() != expected:
                changed.append(rel)
                return
            path = set_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            partial = path.with_name(path.name + ".part")
            partial.write_bytes(data)
            partial.replace(path)

    await asyncio.gather(*(download(rel, expected) for rel, expected in wanted.items()))
    problems = []
    if missing:
        problems.append(_listing("not in the bucket", missing))
    if changed:
        problems.append(_listing("different from the manifest's sha256", changed))
    if problems:
        raise ReplayTransferError("; ".join(problems))
    return len(wanted)
