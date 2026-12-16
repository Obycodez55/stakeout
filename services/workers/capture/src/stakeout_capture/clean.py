import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from stakeout_capture.replay import PLATFORM_REPLAY
from stakeout_shared.db import (
    Alert,
    AlertDelivery,
    AudioEnergy,
    CaptureSession,
    ChatWindow,
    Feedback,
    Follow,
    FuserRun,
    HypePoint,
    ModelCall,
    Moment,
    Stream,
    Summary,
    TranscriptChunk,
    Trigger,
    TriggerEvaluation,
    create_engine,
)
from stakeout_shared.segments import REPLAY_PREFIX, key_prefix
from stakeout_shared.settings import Settings
from stakeout_shared.storage import S3Client, create_s3_client

RUN_TABLES: tuple[Any, ...] = (
    Alert,
    Follow,
    Trigger,
    TriggerEvaluation,
    HypePoint,
    ChatWindow,
    AudioEnergy,
    Moment,
    FuserRun,
    Summary,
    TranscriptChunk,
    CaptureSession,
)
CHILD_TABLES: tuple[Any, ...] = (AlertDelivery, Feedback)
DELETE_BATCH = 1000
_OLDER_THAN = re.compile(r"(\d+)([dhm])")
_UNITS = {"d": "days", "h": "hours", "m": "minutes"}

log = structlog.get_logger("stakeout.replay.clean")


@dataclass(frozen=True)
class RunInfo:
    stream_pk: uuid.UUID
    stream_id: str
    set_name: str
    run_id: str
    updated_at: datetime
    running: bool
    rows: dict[str, int]
    objects: int
    bytes: int

    @property
    def prefix(self) -> str:
        return key_prefix(self.stream_id, "file", self.run_id) + "/"


def parse_older_than(text: str) -> timedelta:
    match = _OLDER_THAN.fullmatch(text)
    if match is None:
        raise ValueError(f"--older-than {text!r} isn't a number and a unit: 7d, 12h or 90m")
    return timedelta(**{_UNITS[match.group(2)]: int(match.group(1))})


def parse_replay_stream_id(stream_id: str) -> tuple[str, str] | None:
    if not stream_id.startswith(REPLAY_PREFIX):
        return None
    set_name, _, run_id = stream_id.removeprefix(REPLAY_PREFIX).rpartition(":")
    return (set_name, run_id) if set_name and run_id else None


async def _prefix_usage(s3: S3Client, bucket: str, prefix: str) -> tuple[int, int]:
    objects = total = 0
    paginator = s3.get_paginator("list_objects_v2")
    async for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            objects += 1
            total += obj["Size"]
    return objects, total


def _children_of(table: Any, stream_pk: uuid.UUID) -> ColumnElement[bool]:
    alerts = select(Alert.id).where(Alert.stream_id == stream_pk)
    if table is AlertDelivery:
        return AlertDelivery.alert_id.in_(alerts)
    moments = select(Moment.id).where(Moment.stream_id == stream_pk)
    return or_(Feedback.alert_id.in_(alerts), Feedback.moment_id.in_(moments))


async def _row_counts(engine: AsyncEngine, pk: uuid.UUID) -> dict[str, int]:
    counts: dict[str, int] = {}
    async with engine.connect() as conn:
        for table in (*CHILD_TABLES, *RUN_TABLES, ModelCall):
            where = _children_of(table, pk) if table in CHILD_TABLES else table.stream_id == pk
            counts[table.__tablename__] = int(
                await conn.scalar(select(func.count()).select_from(table).where(where)) or 0
            )
    return counts


async def list_runs(
    engine: AsyncEngine,
    s3: S3Client,
    bucket: str,
    *,
    older_than: timedelta | None = None,
    set_name: str | None = None,
    run_id: str | None = None,
) -> list[RunInfo]:
    cutoff = datetime.now(UTC) - older_than if older_than else None
    async with engine.connect() as conn:
        streams = (
            await conn.execute(
                select(Stream.id, Stream.stream_id, Stream.updated_at)
                .where(Stream.platform == PLATFORM_REPLAY)
                .order_by(Stream.updated_at, Stream.stream_id)
            )
        ).all()
        open_sessions = set(
            await conn.scalars(
                select(CaptureSession.stream_id).where(CaptureSession.ended_at.is_(None))
            )
        )
    runs: list[RunInfo] = []
    for pk, stream_id, updated_at in streams:
        parsed = parse_replay_stream_id(stream_id)
        if parsed is None:
            continue
        run_set, run = parsed
        if (
            (cutoff and updated_at >= cutoff)
            or (set_name and run_set != set_name)
            or (run_id and run != run_id)
        ):
            continue
        info = RunInfo(
            stream_pk=pk,
            stream_id=stream_id,
            set_name=run_set,
            run_id=run,
            updated_at=updated_at,
            running=pk in open_sessions,
            rows=await _row_counts(engine, pk),
            objects=0,
            bytes=0,
        )
        objects, size = await _prefix_usage(s3, bucket, info.prefix)
        runs.append(RunInfo(**{**info.__dict__, "objects": objects, "bytes": size}))
    return runs


async def _delete_prefix(s3: S3Client, bucket: str, prefix: str) -> None:
    paginator = s3.get_paginator("list_objects_v2")
    async for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        batch = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
        for start in range(0, len(batch), DELETE_BATCH):
            await s3.delete_objects(
                Bucket=bucket, Delete={"Objects": batch[start : start + DELETE_BATCH]}
            )


async def delete_run(engine: AsyncEngine, s3: S3Client, bucket: str, run: RunInfo) -> None:
    if run.running:
        raise RuntimeError(f"{run.stream_id} is still running; let it finish first")
    await _delete_prefix(s3, bucket, run.prefix)
    async with engine.begin() as conn:
        await conn.execute(
            update(ModelCall).where(ModelCall.stream_id == run.stream_pk).values(stream_id=None)
        )
        for table in CHILD_TABLES:
            await conn.execute(delete(table).where(_children_of(table, run.stream_pk)))
        for table in RUN_TABLES:
            await conn.execute(delete(table).where(table.stream_id == run.stream_pk))
        await conn.execute(delete(Stream).where(Stream.id == run.stream_pk))
    log.info("replay.cleaned", stream_id=run.stream_id)


def _megabytes(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB"


def describe(run: RunInfo) -> str:
    rows = ", ".join(f"{name} {count}" for name, count in run.rows.items() if count)
    state = " [running, skipped]" if run.running else ""
    return (
        f"{run.stream_id}  {run.updated_at:%Y-%m-%d %H:%M}  {run.objects} objects "
        f"{_megabytes(run.bytes)}{state}\n    {rows or 'no rows'}"
    )


async def run_clean(
    settings: Settings,
    *,
    older_than: timedelta | None,
    set_name: str | None,
    run_id: str | None,
    yes: bool,
) -> int:
    engine = create_engine(settings.database)
    try:
        async with create_s3_client(settings.storage) as s3:
            bucket = settings.storage.bucket
            runs = await list_runs(
                engine, s3, bucket, older_than=older_than, set_name=set_name, run_id=run_id
            )
            if not runs:
                print("no replay runs match")
                return 0
            for run in runs:
                print(describe(run))
            deletable = [run for run in runs if not run.running]
            totals = f"{len(deletable)} runs, {_megabytes(sum(r.bytes for r in deletable))}"
            if not yes:
                print(f"\n{totals} would be deleted; pass --yes to delete")
                return 0
            for run in deletable:
                await delete_run(engine, s3, bucket, run)
            print(f"\ndeleted {totals}")
            return 0
    finally:
        await engine.dispose()
