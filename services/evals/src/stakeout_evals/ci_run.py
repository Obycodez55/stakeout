import asyncio
import re
import time
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

import httpx
from redis.asyncio import Redis

from stakeout_evals.collect import NotReadyError, check_groups, check_health, required_groups
from stakeout_evals.labels import read_labels
from stakeout_evals.report import ModelUsage, read_report, threshold_failures
from stakeout_shared.replays import MANIFEST_NAME, check_set_name, read_manifest

LONG_RUN_S = 3600.0


class PlanError(Exception):
    pass


def plan_sets(raw: str, replays_dir: Path, *, allow_long: bool) -> list[str]:
    names = list(dict.fromkeys(name for name in re.split(r"[\s,]+", raw) if name))
    if not names:
        raise PlanError("name at least one replay set")
    total = 0.0
    for name in names:
        try:
            set_dir = replays_dir / check_set_name(name)
        except ValueError as exc:
            raise PlanError(str(exc)) from exc
        if not (set_dir / MANIFEST_NAME).is_file():
            raise PlanError(f"{name}: no {MANIFEST_NAME} under {set_dir}; commit the set first")
        # a set without triggers can't miss a threshold, so running it only spends money
        if not read_labels(set_dir).triggers:
            raise PlanError(f"{name}: labels.json labels no triggers")
        total += read_manifest(set_dir).duration
    if total > LONG_RUN_S and not allow_long:
        raise PlanError(
            f"these sets are {total / 60:.1f} minutes in total, over 60: start the run again "
            "with allow_long: true"
        )
    return names


async def wait_until_ready(
    http: httpx.AsyncClient, redis: Redis, timeout_s: float, poll_s: float = 2.0
) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            await check_health(http)
            await check_groups(redis, required_groups(chat=True))
            return
        except NotReadyError:
            if time.monotonic() >= deadline:
                raise
        await asyncio.sleep(poll_s)


def _result_row(name: str, results_dir: Path) -> tuple[str, list[str]]:
    reports = sorted((results_dir / name).glob("*.json"))
    if not reports:
        return f"| {name} | no report | | |", []
    report = read_report(reports[-1])
    collected = report["collected"]
    triggers = report["scores"].get("triggers") or {}
    failures = [f"{name}: {f}" for f in threshold_failures(report)]
    if collected["failure"]:
        failures.append(f"{name}: {collected['failure']}")
    passed = collected["status"] == "complete" and not failures
    ratios = [
        "n/a" if triggers.get(key) is None else f"{triggers[key]:.0%}"
        for key in ("precision", "recall")
    ]
    row = f"| {name} | {'passed' if passed else 'FAILED'} | {ratios[0]} | {ratios[1]} |"
    return row, failures


def format_run_summary(
    usage: Sequence[ModelUsage], set_names: Sequence[str], results_dir: Path
) -> str:
    total = sum((Decimal(u.cost_usd) for u in usage), Decimal(0))
    calls = sum(u.calls for u in usage)
    lines = ["## Trigger evals", "", f"**Total: ${total:.4f}** across {calls} model calls"]
    unpriced = sum(u.unpriced_calls for u in usage)
    if unpriced:
        lines += ["", f"{unpriced} calls have no price, so the total is too low."]
    lines += ["", "| Role | Model | Calls | Errors | Cost |", "|---|---|---|---|---|"]
    lines += [
        f"| {u.role} | {u.provider}:{u.model} | {u.calls} | {u.errors}"
        f" | ${Decimal(u.cost_usd):.4f} |"
        for u in usage
    ]
    if set_names:
        rows = [_result_row(name, results_dir) for name in set_names]
        lines += ["", "| Set | Result | Precision | Recall |", "|---|---|---|---|"]
        lines += [row for row, _ in rows]
        failures = [f"- {failure}" for _, found in rows for failure in found]
        if failures:
            lines += ["", *failures]
    return "\n".join(lines)
