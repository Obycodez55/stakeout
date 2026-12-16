import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

import httpx

from stakeout_evals.collect import NotReadyError
from stakeout_evals.compiler_eval import (
    PASS_THRESHOLD,
    format_compiler_summary,
    load_samples,
    run_samples,
    write_compiler_report,
)
from stakeout_evals.labels import read_labels
from stakeout_evals.report import (
    Collected,
    build_report,
    find_report,
    format_summary,
    passed,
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
from stakeout_shared.compiler import COMPILER_ROLE, compile_trigger
from stakeout_shared.db import create_engine
from stakeout_shared.logging import configure_logging
from stakeout_shared.models import Models
from stakeout_shared.redis import create_redis
from stakeout_shared.replays import read_manifest
from stakeout_shared.settings import (
    ModelsSettings,
    Settings,
    SettingsError,
    get_models_settings,
    get_settings,
)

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
                    auth_secret=settings.auth.jwt_secret,
                )
            )
    finally:
        await redis.aclose()
        await engine.dispose()
    report = build_report(collected, labels)
    path = write_report(results_dir, report)
    print(format_summary(report))
    print(f"\nreport: {path}")
    return 0 if passed(report) else 1


async def _compile_samples(
    settings: ModelsSettings, samples_path: Path, min_pass: int, results_dir: Path
) -> int:
    samples = load_samples(samples_path)
    models = Models.from_settings(settings, None, [COMPILER_ROLE])
    try:
        result = await run_samples(samples, lambda text: compile_trigger(models, text))
    finally:
        await models.aclose()
    path = write_compiler_report(results_dir, result, profile=settings.profile)
    print(format_compiler_summary(result, min_pass))
    print(f"\nreport: {path}")
    return 0 if result.passed >= min_pass else 1


def _score(run_id: str, replays_dir: Path, results_dir: Path) -> int:
    path = find_report(results_dir, run_id)
    collected = Collected.model_validate(read_report(path)["collected"])
    labels = read_labels(replays_dir / collected.set_name)
    report = build_report(collected, labels)
    write_report(results_dir, report)
    print(format_summary(report))
    print(f"\nreport: {path}")
    return 0 if passed(report) else 1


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
    compiler = sub.add_parser("compiler", help="compile the sample triggers and check the results")
    compiler.add_argument("--samples", type=Path, default=Path("evals/compiler/samples.json"))
    compiler.add_argument("--min-pass", type=int, default=PASS_THRESHOLD)
    args = parser.parse_args(argv)
    try:
        if args.command == "score":
            return _score(args.run_id, args.replays_dir, args.results_dir)
        configure_logging()
        if args.command == "compiler":
            return asyncio.run(
                _compile_samples(
                    get_models_settings(), args.samples, args.min_pass, args.results_dir
                )
            )
        settings = get_settings()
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
    except (SettingsError, NotReadyError, httpx.HTTPError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
