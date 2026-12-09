import re
import shutil
import tempfile
import wave
from collections.abc import Sequence
from pathlib import Path

from stakeout_capture.chat import ChatLine, write_chat
from stakeout_capture.ffmpeg import ffmpeg_version, require_ffmpeg, run
from stakeout_capture.frames import select_frames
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

SAMPLE_RATE = 16000
CHUNK_SECONDS = 5.0
SCENE_THRESHOLD = 0.3
MIN_FRAME_GAP = 2.0
SCHEDULED_INTERVAL = 20.0
MAX_FRAME_SIDE = 1280
JPEG_QSCALE = "5"

_QUIET = ["ffmpeg", "-y", "-v", "error"]
SCENE_TIME = re.compile(r"lavfi\.scd\.time=([0-9.]+)")
FRAME_TIME = re.compile(r"pts_time:([0-9.]+)")


def decode_pcm(src: Path, dest: Path) -> int:
    run(
        [
            *_QUIET,
            "-i",
            str(src),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-f",
            "s16le",
            str(dest),
        ]
    )
    return dest.stat().st_size // 2


def write_chunks(pcm: Path, media_dir: Path, audio: AudioInfo) -> dict[str, str]:
    hashes: dict[str, str] = {}
    with pcm.open("rb") as f:
        for seq in range(audio.chunk_count):
            data = f.read(audio.chunk_sample_count(seq) * 2)
            rel = audio_file(seq)
            path = media_dir.parent / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(audio.sample_rate)
                w.writeframes(data)
            hashes[rel] = sha256_file(path)
    return hashes


def detect_scenes(src: Path) -> tuple[list[int], int]:
    # scdet's threshold is a 0-100 percentage; ours is a fraction
    graph = f"scale=320:-2,scdet=threshold={SCENE_THRESHOLD * 100:g},metadata=mode=print:file=-"
    out = run(["ffmpeg", "-v", "error", "-i", str(src), "-an", "-vf", graph, "-f", "null", "-"])
    scenes = [round(float(m) * 1000) for m in SCENE_TIME.findall(out.stdout)]
    frames = [round(float(m) * 1000) for m in FRAME_TIME.findall(out.stdout)]
    return scenes, max(frames, default=-1) + 1


def extract_frame(src: Path, time_ms: int, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    side = MAX_FRAME_SIDE
    scale = f"scale=w='if(gt(iw,ih),min({side},iw),-2)':h='if(gt(iw,ih),-2,min({side},ih))'"
    seek = f"{time_ms / 1000:.3f}"
    quality = ["-q:v", JPEG_QSCALE]
    run([*_QUIET, "-ss", seek, "-i", str(src), "-frames:v", "1", "-vf", scale, *quality, str(dest)])


def build_replay_set(
    src: Path,
    name: str,
    replays_dir: Path,
    *,
    origin: str | None = None,
    force: bool = False,
    chat: tuple[str, Sequence[ChatLine]] | None = None,
) -> Path:
    require_ffmpeg()
    set_dir = replays_dir / name
    if (set_dir / MANIFEST_NAME).exists() and not force:
        raise RuntimeError(
            f"replay set {name!r} already exists at {set_dir}; pass --force to rebuild it"
        )
    media_dir = set_dir / "media"
    shutil.rmtree(media_dir, ignore_errors=True)
    (set_dir / MANIFEST_NAME).unlink(missing_ok=True)
    media_dir.mkdir(parents=True)

    with tempfile.TemporaryDirectory() as tmp:
        pcm = Path(tmp) / "audio.s16le"
        total_samples = decode_pcm(src, pcm)
        if total_samples == 0:
            raise RuntimeError(f"{src} has no decodable audio")
        chunk_samples = round(CHUNK_SECONDS * SAMPLE_RATE)
        audio = AudioInfo(
            chunk_seconds=CHUNK_SECONDS,
            chunk_count=-(-total_samples // chunk_samples),
            total_samples=total_samples,
        )
        hashes = write_chunks(pcm, media_dir, audio)

    duration = total_samples / SAMPLE_RATE
    scenes, video_end_ms = detect_scenes(src)
    picks = select_frames(
        min(round(duration * 1000), video_end_ms),
        scenes,
        interval_ms=round(SCHEDULED_INTERVAL * 1000),
        min_gap_ms=round(MIN_FRAME_GAP * 1000),
    )
    frames: list[FrameEntry] = []
    for pick in picks:
        rel = frame_file(pick.time_ms)
        extract_frame(src, pick.time_ms, set_dir / rel)
        hashes[rel] = sha256_file(set_dir / rel)
        frames.append(FrameEntry(stream_time=pick.time_ms / 1000, reason=pick.reason, file=rel))

    chat_info = write_chat(set_dir, *chat) if chat is not None else None
    write_manifest(
        set_dir,
        ReplayManifest(
            name=name,
            duration=duration,
            audio=audio,
            frames=frames,
            sha256=hashes,
            provenance=Provenance(
                origin=origin or src.name,
                end_offset=duration,
                ffmpeg_version=ffmpeg_version(),
            ),
            build=BuildParameters(
                scene_threshold=SCENE_THRESHOLD,
                min_frame_gap=MIN_FRAME_GAP,
                scheduled_interval=SCHEDULED_INTERVAL,
            ),
            chat=chat_info,
        ),
    )
    return set_dir
