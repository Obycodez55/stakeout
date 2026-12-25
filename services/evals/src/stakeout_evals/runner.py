import asyncio
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_evals.collect import (
    check_groups,
    check_health,
    fetch_hype,
    fetch_moments,
    hype_complete,
    required_groups,
)
from stakeout_evals.labels import Labels
from stakeout_evals.report import Collected
from stakeout_evals.store import (
    chunk_to_moment_latency,
    final_fuser_run_exists,
    model_usage,
    stream_pk,
)
from stakeout_shared.replays import ReplayManifest
from stakeout_shared.segments import replay_stream_id
from stakeout_shared.settings import HypeSettings

POLL_SECONDS = 2.0
TIMEOUT_FACTOR = 3
Playback = Literal["realtime", "fast"]
TIMEOUT_SLACK_SECONDS = 120.0
STDERR_TAIL_CHARS = 600

log = structlog.get_logger("stakeout.evals")


@dataclass(frozen=True)
class EvalConfig:
    set_dir: Path
    manifest: ReplayManifest
    labels: Labels
    run_id: str
    profile: str
    http: httpx.AsyncClient
    engine: AsyncEngine
    redis: Redis
    replay_command: Sequence[str]
    hype: HypeSettings
    pace: Playback = "realtime"
    env: Mapping[str, str] | None = None
    poll_seconds: float = POLL_SECONDS


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


def timeout_seconds(duration_s: float, pace: Playback = "realtime") -> float:
    playing = duration_s if pace == "realtime" else 0.0
    return playing + TIMEOUT_FACTOR * duration_s + TIMEOUT_SLACK_SECONDS


def replay_args(set_dir: Path, run_id: str, pace: Playback) -> list[str]:
    return [
        "--replays-dir",
        str(set_dir.parent),
        "replay",
        set_dir.name,
        "--pace",
        pace,
        "--run-id",
        run_id,
    ]


async def _play(config: EvalConfig, deadline: float) -> str | None:
    process = await asyncio.create_subprocess_exec(
        *config.replay_command,
        *replay_args(config.set_dir, config.run_id, config.pace),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=None if config.env is None else dict(config.env),
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), deadline - time.monotonic())
    except TimeoutError:
        process.kill()
        await process.wait()
        return "the replay didn't finish playing in time"
    if process.returncode != 0:
        tail = stderr.decode(errors="replace").strip()[-STDERR_TAIL_CHARS:]
        return f"the replay exited with status {process.returncode}: {tail}"
    return None


async def _collect(
    config: EvalConfig, stream_id: str, pk: uuid.UUID | None, failure: str | None
) -> Collected:
    duration = config.manifest.duration
    collected = Collected(
        set_name=config.manifest.name,
        run_id=config.run_id,
        stream_id=stream_id,
        duration_s=duration,
        status="failed" if failure else "complete",
        failure=failure,
        profile=config.profile,
        pace=config.pace,
    )
    if pk is None:
        return collected
    collected.moments = await fetch_moments(config.http, str(pk))
    collected.hype = await fetch_hype(config.http, str(pk), duration)
    collected.model_calls = await model_usage(config.engine, pk)
    collected.latency_s = await chunk_to_moment_latency(config.engine, pk)
    return collected


async def run_eval(config: EvalConfig) -> Collected:
    manifest = config.manifest
    await check_health(config.http)
    await check_groups(config.redis, required_groups(chat=manifest.chat is not None))
    stream_id = replay_stream_id(manifest.name, config.run_id)
    timeout = timeout_seconds(manifest.duration, config.pace)
    deadline = time.monotonic() + timeout
    failure = await _play(config, deadline)
    pk: uuid.UUID | None = None
    last_seq = manifest.audio.chunk_count - 1
    waiting = "the replay to register"
    while failure is None:
        pk = await stream_pk(config.engine, stream_id)
        if pk is not None:
            waiting = "the final fuser run"
            if await final_fuser_run_exists(config.engine, pk, config.run_id, last_seq):
                hype = await fetch_hype(config.http, str(pk), manifest.duration)
                waiting = "the last hype point"
                if hype_complete(
                    available=hype.available,
                    duration_s=manifest.duration,
                    points=hype.points,
                    hype=config.hype,
                ):
                    break
        if time.monotonic() >= deadline:
            failure = f"timed out after {timeout:.0f} s waiting for {waiting}"
            break
        await asyncio.sleep(config.poll_seconds)
    if failure:
        log.warning("evals.failed", run_id=config.run_id, failure=failure)
    return await _collect(config, stream_id, pk, failure)


def default_replay_command() -> list[str]:
    return [sys.executable, "-m", "stakeout_capture.cli"]
