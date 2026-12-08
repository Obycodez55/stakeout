import asyncio
import re
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import structlog

from stakeout_shared.redis import create_redis
from stakeout_shared.replays import FrameEntry, audio_file, read_manifest, verify_media
from stakeout_shared.segments import SegmentFrame, publish_segment, replay_stream_id
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client

Pace = Literal["realtime", "fast"]

log = structlog.get_logger("stakeout.replay")

_RUN_ID = re.compile(r"[A-Za-z0-9_-]+")


class ReplayMediaError(RuntimeError):
    pass


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


def check_run_id(run_id: str) -> str:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError(f"run id {run_id!r} may only contain letters, digits, '-' and '_'")
    return run_id


def pace_delay(pace: Pace, stream_time: float, elapsed: float) -> float:
    if pace == "fast":
        return 0.0
    return max(0.0, stream_time - elapsed)


def frames_in(frames: Sequence[FrameEntry], start: float, duration: float) -> list[FrameEntry]:
    return [f for f in frames if start <= f.stream_time < start + duration]


async def play_replay(
    set_dir: Path,
    settings: Settings,
    *,
    run_id: str | None = None,
    pace: Pace = "realtime",
) -> str:
    manifest = read_manifest(set_dir)
    check = verify_media(set_dir, manifest)
    if check.missing:
        raise ReplayMediaError(
            f"replay set {manifest.name!r} is missing {len(check.missing)} media files "
            f"(first: {check.missing[0]}); rebuild it with `just replay-build`"
        )
    if check.changed:
        # Media rebuilt from provenance needn't be byte-identical; labels key on stream_time.
        log.warning("replay.media_changed", set=manifest.name, files=len(check.changed))
    run_id = check_run_id(run_id or new_run_id())
    stream_id = replay_stream_id(manifest.name, run_id)
    audio = manifest.audio
    redis = create_redis(settings.redis)
    try:
        async with create_s3_client(settings.storage) as s3:
            started = time.monotonic()
            for seq in range(audio.chunk_count):
                stream_time = audio.chunk_stream_time(seq)
                await asyncio.sleep(pace_delay(pace, stream_time, time.monotonic() - started))
                frames = [
                    SegmentFrame(f.stream_time, f.reason, (set_dir / f.file).read_bytes())
                    for f in frames_in(manifest.frames, stream_time, audio.chunk_duration(seq))
                ]
                await publish_segment(
                    redis,
                    s3,
                    bucket=settings.storage.bucket,
                    bus=settings.bus,
                    stream_id=stream_id,
                    source="file",
                    capture_id=run_id,
                    seq=seq,
                    stream_time=stream_time,
                    audio=(set_dir / audio_file(seq)).read_bytes(),
                    frames=frames,
                )
    finally:
        await redis.aclose()
    return stream_id
