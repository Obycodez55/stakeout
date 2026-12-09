import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

FORMAT_VERSION = 1
MANIFEST_NAME = "manifest.json"
CHAT_FILE = "media/chat.jsonl"


class UnsupportedFormatVersionError(ValueError):
    pass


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
