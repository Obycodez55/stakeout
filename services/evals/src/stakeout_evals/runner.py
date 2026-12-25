import asyncio
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Literal

import httpx
import structlog
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_evals.collect import (
    PRODUCER_GROUPS,
    TRIGGER_GROUPS,
    NotReadyError,
    check_groups,
    check_health,
    create_triggers,
    fetch_alerts,
    fetch_hype,
    fetch_moments,
    groups_passed,
    hype_complete,
    required_groups,
    stream_heads,
)
from stakeout_evals.labels import Labels
from stakeout_evals.report import Collected, TriggerRecord
from stakeout_evals.store import (
    chunk_to_moment_latency,
    ensure_follow,
    evaluation_counts,
    feedback_counts,
    final_fuser_run_exists,
    match_pinned,
    model_usage,
    pin_triggers,
    playback_started_at,
    stream_pk,
)
from stakeout_shared.auth import mint_token
from stakeout_shared.db import ensure_user
from stakeout_shared.replays import ReplayManifest
from stakeout_shared.segments import replay_stream_id
from stakeout_shared.settings import HypeSettings

POLL_SECONDS = 2.0
TIMEOUT_FACTOR = 3
Playback = Literal["realtime", "fast"]
TIMEOUT_SLACK_SECONDS = 120.0
STDERR_TAIL_CHARS = 600
TOKEN_SLACK_SECONDS = 3600.0
EVAL_USER_ID = uuid.UUID("00000000-0000-7000-8000-00000000e7a1")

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
    auth_secret: SecretStr | None = None
    pinned: Sequence[TriggerRecord] | None = None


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


async def _capture(config: EvalConfig, args: list[str], deadline: float, step: str) -> str | None:
    process = await asyncio.create_subprocess_exec(
        *config.replay_command,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=None if config.env is None else dict(config.env),
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), deadline - time.monotonic())
    except TimeoutError:
        process.kill()
        await process.wait()
        return f"the replay didn't finish {step} in time"
    if process.returncode != 0:
        tail = stderr.decode(errors="replace").strip()[-STDERR_TAIL_CHARS:]
        return f"the replay exited with status {process.returncode}: {tail}"
    return None


async def _set_up_eval_user(
    config: EvalConfig, stream_id: str, token: str, deadline: float
) -> tuple[list[TriggerRecord], str | None]:
    args = replay_args(config.set_dir, config.run_id, config.pace)
    failure = await _capture(config, [*args, "--register-only"], deadline, "registering")
    if failure:
        return [], failure
    pk = await stream_pk(config.engine, stream_id)
    if pk is None:
        return [], "the replay registered no stream"
    await ensure_user(config.engine, EVAL_USER_ID)
    await ensure_follow(config.engine, EVAL_USER_ID, pk)
    if config.pinned is None:
        return await create_triggers(config.http, str(pk), token, config.labels.triggers), None
    records = match_pinned(config.labels.triggers, config.pinned)
    return await pin_triggers(config.engine, EVAL_USER_ID, pk, records), None


async def _collect(
    config: EvalConfig,
    stream_id: str,
    pk: uuid.UUID | None,
    failure: str | None,
    triggers: list[TriggerRecord],
    token: str,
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
        triggers=triggers,
    )
    if pk is None:
        return collected
    collected.moments = await fetch_moments(config.http, str(pk), token)
    collected.hype = await fetch_hype(config.http, str(pk), token, duration)
    collected.model_calls = await model_usage(config.engine, pk)
    collected.latency_s = await chunk_to_moment_latency(config.engine, pk)
    collected.alerts = await fetch_alerts(config.http, str(pk), token)
    collected.evaluations = await evaluation_counts(config.engine, pk)
    collected.feedback = await feedback_counts(config.engine)
    collected.playback_started_at = await playback_started_at(config.engine, config.run_id)
    return collected


async def _drain(config: EvalConfig, groups: Sequence[tuple[str, str]], deadline: float) -> bool:
    heads = await stream_heads(config.redis, groups)
    while not await groups_passed(config.redis, groups, heads):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(config.poll_seconds)
    return True


async def run_eval(config: EvalConfig) -> Collected:
    manifest = config.manifest
    await check_health(config.http)
    await check_groups(config.redis, required_groups(chat=manifest.chat is not None))
    stream_id = replay_stream_id(manifest.name, config.run_id)
    timeout = timeout_seconds(manifest.duration, config.pace)
    if config.auth_secret is None:
        raise NotReadyError("an eval reads its alerts from the API: set AUTH__JWT_SECRET")
    ttl = timedelta(seconds=timeout + TOKEN_SLACK_SECONDS)
    token = mint_token(config.auth_secret, EVAL_USER_ID, ttl)
    deadline = time.monotonic() + timeout
    triggers, failure = await _set_up_eval_user(config, stream_id, token, deadline)
    if failure is None:
        args = replay_args(config.set_dir, config.run_id, config.pace)
        failure = await _capture(config, args, deadline, "playing")
    pk: uuid.UUID | None = None
    last_seq = manifest.audio.chunk_count - 1
    waiting = "the replay to register"
    while failure is None:
        pk = await stream_pk(config.engine, stream_id)
        if pk is not None:
            waiting = "the final fuser run"
            if await final_fuser_run_exists(config.engine, pk, config.run_id, last_seq):
                hype = await fetch_hype(config.http, str(pk), token, manifest.duration)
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
    # the triggers groups' heads are only final once their producers are done
    if failure is None and not (
        await _drain(config, PRODUCER_GROUPS, deadline)
        and await _drain(config, TRIGGER_GROUPS, deadline)
    ):
        failure = "timed out waiting for the workers to catch up"
    if failure:
        log.warning("evals.failed", run_id=config.run_id, failure=failure)
    return await _collect(config, stream_id, pk, failure, triggers, token)


def default_replay_command() -> list[str]:
    return [sys.executable, "-m", "stakeout_capture.cli"]
