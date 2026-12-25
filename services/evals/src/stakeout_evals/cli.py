import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

import httpx

from stakeout_evals.ci_run import PlanError, format_run_summary, plan_sets, wait_until_ready
from stakeout_evals.collect import NotReadyError
from stakeout_evals.compiler_eval import (
    PASS_THRESHOLD,
    format_compiler_summary,
    load_samples,
    run_samples,
    write_compiler_report,
)
from stakeout_evals.harness import (
    DEFAULT_REPEATS,
    compile_labels,
    load_compiled,
    load_decisions,
    load_run,
    prefilter,
    rehype,
    rejudge,
    reroute,
    save_compiled,
    verifier_calls,
)
from stakeout_evals.labels import read_labels
from stakeout_evals.report import (
    Collected,
    build_report,
    find_report,
    format_prefilter,
    format_rehype,
    format_rejudge,
    format_reroute,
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
from stakeout_evals.store import match_pinned, model_usage
from stakeout_shared.compiler import COMPILER_ROLE, compile_trigger
from stakeout_shared.db import create_engine
from stakeout_shared.logging import configure_logging
from stakeout_shared.models import Models
from stakeout_shared.redis import create_redis
from stakeout_shared.replays import read_manifest
from stakeout_shared.segments import replay_stream_id
from stakeout_shared.settings import (
    ModelsSettings,
    Settings,
    SettingsError,
    get_models_settings,
    get_settings,
)
from stakeout_triggers.cascade import CONFIRMER_ROLE, VERIFIER_ROLE

DEFAULT_API_URL = "http://127.0.0.1:8000"
HTTP_TIMEOUT_SECONDS = 30.0


async def _run(
    settings: Settings,
    set_dir: Path,
    run_id: str,
    api_url: str,
    results_dir: Path,
    pace: Playback,
    pin_compiled: Path | None,
) -> int:
    manifest = read_manifest(set_dir)
    labels = read_labels(set_dir)
    pinned = None
    if pin_compiled is not None:
        pinned = load_compiled(pin_compiled)
        match_pinned(labels.triggers, pinned)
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
                    pinned=pinned,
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


async def _wait(settings: Settings, api_url: str, timeout_s: float) -> int:
    redis = create_redis(settings.redis)
    try:
        async with httpx.AsyncClient(base_url=api_url, timeout=HTTP_TIMEOUT_SECONDS) as http:
            await wait_until_ready(http, redis, timeout_s)
    finally:
        await redis.aclose()
    return 0


async def _summary(settings: Settings, set_names: list[str], results_dir: Path) -> int:
    engine = create_engine(settings.database)
    try:
        usage = await model_usage(engine)
    finally:
        await engine.dispose()
    print(format_run_summary(usage, set_names, results_dir))
    return 0


async def _rejudge(args: argparse.Namespace, settings: Settings) -> int:
    set_dir = args.replays_dir / args.set
    labels = read_labels(set_dir)
    stream_id = replay_stream_id(read_manifest(set_dir).name, args.run)
    out_dir = args.results_dir / args.set
    engine = create_engine(settings.database)
    try:
        run = await load_run(engine, stream_id, read_manifest(set_dir).duration)
        if args.command == "prefilter":
            records = load_compiled(args.compiled)
            result = prefilter(run, labels.triggers, records, settings.triggers)
            print(format_prefilter(result))
            return 0
        if args.command == "hype":
            print(format_rehype(rehype(run, labels, settings.hype)))
            return 0
        if args.command == "reroute":
            stored, decisions = await load_decisions(engine, run.stream.id, labels.triggers)
            result = reroute(
                run,
                labels.triggers,
                stored,
                decisions,
                settings.triggers,
                cooldown_s=args.cooldown,
            )
            print(format_reroute(result))
            return 0
        roles = [COMPILER_ROLE, VERIFIER_ROLE, CONFIRMER_ROLE]
        models = Models.from_settings(settings.models, engine, roles)
        try:
            if args.compile:
                records = await compile_labels(models, labels.triggers, run.stream.title)
                saved = out_dir / f"compiled-{args.run}.json"
                save_compiled(saved, records)
                print(f"compiled forms saved to {saved}; pass --compiled for later repeats")
            else:
                records = load_compiled(args.compiled)
            if args.dry_run:
                calls = verifier_calls(run, records, settings.triggers)
                print(
                    f"up to {calls} verifier calls a repeat, {calls * args.repeats} in all;"
                    " confirmer calls depend on the answers"
                )
                return 0
            result = await rejudge(
                run,
                labels,
                records,
                models,
                settings.triggers,
                engine,
                repeats=args.repeats,
            )
        finally:
            await models.aclose()
    finally:
        await engine.dispose()
    path = out_dir / f"rejudge-{args.run}-{new_run_id()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(format_rejudge(result))
    print(f"\nreport: {path}")
    return 0


async def _compile_samples(
    settings: ModelsSettings, samples_path: Path, min_pass: int, results_dir: Path
) -> int:
    samples = load_samples(samples_path)
    models = Models.from_settings(settings, None, [COMPILER_ROLE])
    try:
        result = await run_samples(
            samples, lambda text, title: compile_trigger(models, text, title=title)
        )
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
    run.add_argument(
        "--pin-compiled",
        type=Path,
        help="create the triggers from an earlier report's compiled forms, with no compiler call",
    )
    score = sub.add_parser("score", help="score an existing run again without replaying")
    score.add_argument("run_id")
    plan = sub.add_parser("plan", help="check the sets of a workflow run before it spends")
    plan.add_argument("--sets", required=True, help="set names, separated by spaces or commas")
    plan.add_argument("--allow-long", action="store_true", help="allow over 60 minutes in total")
    wait = sub.add_parser("wait", help="wait until the API and the workers are up")
    wait.add_argument("--api-url", default=DEFAULT_API_URL)
    wait.add_argument("--timeout", type=float, default=180.0)
    summary = sub.add_parser("summary", help="print the cost and results of a run as markdown")
    summary.add_argument("sets", nargs="*")
    compiler = sub.add_parser("compiler", help="compile the sample triggers and check the results")
    compiler.add_argument("--samples", type=Path, default=Path("evals/compiler/samples.json"))
    compiler.add_argument("--min-pass", type=int, default=PASS_THRESHOLD)
    offline = {
        "prefilter": "run the prefilter over a stored run's transcript",
        "rejudge": "walk a stored run's transcript through the cascade again (paid)",
    }
    for name, about in offline.items():
        command = sub.add_parser(name, help=about)
        command.add_argument("set")
        command.add_argument("--run", required=True)
        forms = command.add_mutually_exclusive_group(required=True)
        forms.add_argument("--compiled", type=Path, help="compiled forms from an earlier report")
        if name == "rejudge":
            forms.add_argument("--compile", action="store_true", help="compile them once (paid)")
            command.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
            command.add_argument("--dry-run", action="store_true", help="count the calls only")
    command = sub.add_parser("reroute", help="re-apply thresholds to a stored run's decisions")
    command.add_argument("set")
    command.add_argument("--run", required=True)
    command.add_argument("--cooldown", type=int, help="seconds, for every repeating trigger")
    command = sub.add_parser("hype", help="score a stored run's hype again with other weights")
    command.add_argument("set")
    command.add_argument("--run", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "score":
            return _score(args.run_id, args.replays_dir, args.results_dir)
        if args.command == "plan":
            names = plan_sets(args.sets, args.replays_dir, allow_long=args.allow_long)
            print(f"sets={' '.join(names)}")
            return 0
        configure_logging()
        if args.command == "compiler":
            return asyncio.run(
                _compile_samples(
                    get_models_settings(), args.samples, args.min_pass, args.results_dir
                )
            )
        settings = get_settings()
        if args.command in (*offline, "reroute", "hype"):
            return asyncio.run(_rejudge(args, settings))
        if args.command == "wait":
            return asyncio.run(_wait(settings, args.api_url, args.timeout))
        if args.command == "summary":
            return asyncio.run(_summary(settings, args.sets, args.results_dir))
        return asyncio.run(
            _run(
                settings,
                args.replays_dir / args.set,
                args.run_id or new_run_id(),
                args.api_url,
                args.results_dir,
                args.pace,
                args.pin_compiled,
            )
        )
    except (
        SettingsError,
        NotReadyError,
        PlanError,
        httpx.HTTPError,
        OSError,
        ValueError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
