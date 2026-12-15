import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

import httpx

from stakeout_evals.collect import NotReadyError
from stakeout_evals.labels import read_labels
from stakeout_evals.report import (
    Collected,
    build_report,
    find_report,
    format_summary,
    read_report,
    write_report,
)
from stakeout_evals.runner import (
    EvalConfig,
    Playback,
    default_replay_command,
    new_run_id,
    run_eval,
)
from stakeout_shared.db import create_engine
from stakeout_shared.logging import configure_logging
from stakeout_shared.redis import create_redis
from stakeout_shared.replays import read_manifest
from stakeout_shared.settings import Settings, SettingsError, get_settings

DEFAULT_API_URL = "http://127.0.0.1:8000"
HTTP_TIMEOUT_SECONDS = 30.0


async def _run(
    settings: Settings, set_dir: Path, run_id: str, api_url: str, results_dir: Path, pace: Playback
) -> int:
    manifest = read_manifest(set_dir)
    labels = read_labels(set_dir)
    engine = create_engine(settings.database)
    redis = create_redis(settings.redis)
    try:
        async with httpx.AsyncClient(base_url=api_url, timeout=HTTP_TIMEOUT_SECONDS) as http:
            collected = await run_eval(
                EvalConfig(
                    set_dir=set_dir,
                    manifest=manifest,
                    labels=labels,
                    run_id=run_id,
                    profile=settings.models.profile,
                    http=http,
                    engine=engine,
                    redis=redis,
                    replay_command=default_replay_command(),
                    hype=settings.hype,
                    pace=pace,
                )
            )
    finally:
        await redis.aclose()
        await engine.dispose()
    report = build_report(collected, labels)
    path = write_report(results_dir, report)
    print(format_summary(report))
    print(f"\nreport: {path}")
    return 0 if collected.status == "complete" else 1


def _score(run_id: str, replays_dir: Path, results_dir: Path) -> int:
    path = find_report(results_dir, run_id)
    collected = Collected.model_validate(read_report(path)["collected"])
    labels = read_labels(replays_dir / collected.set_name)
    report = build_report(collected, labels)
    write_report(results_dir, report)
    print(format_summary(report))
    print(f"\nreport: {path}")
    return 0 if collected.status == "complete" else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stakeout-evals")
    parser.add_argument("--replays-dir", type=Path, default=Path("replays"))
    parser.add_argument("--results-dir", type=Path, default=Path("evals/results"))
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="play a replay set through the running stack and score it")
    run.add_argument("set")
    run.add_argument("--run-id")
    run.add_argument("--api-url", default=DEFAULT_API_URL)
    run.add_argument("--pace", choices=["realtime", "fast"], default="realtime")
    score = sub.add_parser("score", help="score an existing run again without replaying")
    score.add_argument("run_id")
    args = parser.parse_args(argv)
    try:
        if args.command == "score":
            return _score(args.run_id, args.replays_dir, args.results_dir)
        settings = get_settings()
        configure_logging()
        return asyncio.run(
            _run(
                settings,
                args.replays_dir / args.set,
                args.run_id or new_run_id(),
                args.api_url,
                args.results_dir,
                args.pace,
            )
        )
    except (SettingsError, NotReadyError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
