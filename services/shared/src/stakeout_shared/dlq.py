import argparse
import asyncio
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis

from stakeout_shared.bus import dlq_stream, trim_threshold_ms
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import BusSettings, SettingsError, get_settings

DEFAULT_LIST_LIMIT = 20
DLQ_PATTERN = "stakeout.*.dlq"
ERROR_WIDTH = 80


@dataclass(frozen=True)
class DlqEntry:
    entry_id: str
    type: str
    id: str
    data: str
    error: str
    failed_at: str
    source_stream: str | None


@dataclass
class RedrivePlan:
    items: list[tuple[DlqEntry, str]] = field(default_factory=list)
    skipped: list[tuple[DlqEntry, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _field(fields: Mapping[Any, Any], name: str) -> str | None:
    value = fields.get(name)
    if value is None:
        value = fields.get(name.encode())
    return None if value is None else _text(value)


def parse_entry(entry_id: Any, fields: Mapping[Any, Any]) -> DlqEntry:
    return DlqEntry(
        entry_id=_text(entry_id),
        type=_field(fields, "type") or "",
        id=_field(fields, "id") or "",
        data=_field(fields, "data") or "",
        error=_field(fields, "error") or "",
        failed_at=_field(fields, "failed_at") or "",
        source_stream=_field(fields, "source_stream"),
    )


def plan_redrive(
    entries: Sequence[DlqEntry],
    *,
    entry_ids: Sequence[str],
    select_all: bool,
    type: str | None = None,
    stream: str | None = None,
) -> RedrivePlan:
    if not entry_ids and not select_all:
        raise ValueError("name entries to re-drive with --entry or --all")
    plan = RedrivePlan()
    by_id = {entry.entry_id: entry for entry in entries}
    if select_all:
        chosen = list(entries)
    else:
        chosen = [by_id[i] for i in entry_ids if i in by_id]
        plan.missing = [i for i in entry_ids if i not in by_id]
    for entry in chosen:
        if type is not None and entry.type != type:
            continue
        target = entry.source_stream or stream
        if target is None:
            plan.skipped.append((entry, "no source_stream recorded; pass --stream"))
        else:
            plan.items.append((entry, target))
    return plan


async def stage_counts(redis: Redis) -> dict[str, int]:
    counts: dict[str, int] = {}
    async for key in redis.scan_iter(match=DLQ_PATTERN):
        name = _text(key)
        counts[name.removeprefix("stakeout.").removesuffix(".dlq")] = int(await redis.xlen(name))
    return dict(sorted(counts.items()))


async def read_entries(redis: Redis, stage: str, limit: int | None = None) -> list[DlqEntry]:
    raw: Any = await redis.xrevrange(dlq_stream(stage), count=limit)
    return [parse_entry(entry_id, fields) for entry_id, fields in raw]


async def apply_redrive(redis: Redis, stage: str, plan: RedrivePlan, bus: BusSettings) -> int:
    redriven = 0
    for entry, target in plan.items:
        async with redis.pipeline(transaction=True) as pipe:
            envelope: Any = {"type": entry.type, "id": entry.id, "data": entry.data}
            pipe.xadd(target, envelope, minid=trim_threshold_ms(bus), approximate=True)
            pipe.xdel(dlq_stream(stage), entry.entry_id)
            _, deleted = await pipe.execute()
        redriven += int(deleted)
    return redriven


def _age(failed_at: str, now: datetime) -> str:
    try:
        seconds = int((now - datetime.fromisoformat(failed_at)).total_seconds())
    except ValueError:
        return "-"
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h" if seconds < 172800 else f"{seconds // 86400}d"


def format_entry(entry: DlqEntry, now: datetime) -> str:
    error = entry.error.replace("\n", " ")[:ERROR_WIDTH]
    return (
        f"  {entry.entry_id}  {entry.type or '-'}  {entry.id or '-'}  "
        f"{_age(entry.failed_at, now)} ago  {error}"
    )


async def _list(redis: Redis, stage: str | None, limit: int) -> int:
    counts = await stage_counts(redis)
    if not counts:
        print("no dead letters")
        return 0
    for name, count in counts.items():
        print(f"{name}: {count}")
    now = datetime.now(UTC)
    for name in [stage] if stage else counts:
        if name not in counts:
            print(f"{name}: 0")
            continue
        print(f"\n{name} (newest first)")
        for entry in await read_entries(redis, name, limit):
            print(format_entry(entry, now))
    return 0


async def _redrive(redis: Redis, args: argparse.Namespace, bus: BusSettings) -> int:
    entries = await read_entries(redis, args.stage)
    try:
        plan = plan_redrive(
            entries,
            entry_ids=args.entry or [],
            select_all=args.all,
            type=args.type,
            stream=args.stream,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    now = datetime.now(UTC)
    for entry, target in plan.items:
        print(f"{format_entry(entry, now)}\n    -> {target}")
    for entry, reason in plan.skipped:
        print(f"skipped {entry.entry_id}: {reason}")
    for entry_id in plan.missing:
        print(f"not in {args.stage} dlq: {entry_id}")
    if not args.yes:
        print(f"\n{len(plan.items)} entries would be re-driven; pass --yes to do it")
        return 0
    print(f"\nre-drove {await apply_redrive(redis, args.stage, plan, bus)} entries")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m stakeout_shared.dlq")
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list", help="count dead letters per stage and show the newest")
    listing.add_argument("stage", nargs="?")
    listing.add_argument("--limit", type=int, default=DEFAULT_LIST_LIMIT)
    redrive = sub.add_parser("redrive", help="re-publish dead letters to their source stream")
    redrive.add_argument("stage")
    redrive.add_argument("--entry", nargs="+", metavar="ID", help="dead-letter entry ids")
    redrive.add_argument("--all", action="store_true")
    redrive.add_argument("--type", help="only entries of this message type")
    redrive.add_argument("--stream", help="source stream, for entries that don't record one")
    redrive.add_argument("--yes", action="store_true", help="do it; the default only lists")
    args = parser.parse_args(argv)
    try:
        settings = get_settings()
    except SettingsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    async def run() -> int:
        redis = create_redis(settings.redis)
        try:
            if args.command == "list":
                return await _list(redis, args.stage, args.limit)
            return await _redrive(redis, args, settings.bus)
        finally:
            await redis.aclose()

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
