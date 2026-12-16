import argparse
import asyncio
import sys
import tempfile
import uuid
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from stakeout_capture.build import build_replay_set
from stakeout_capture.clean import parse_older_than, run_clean
from stakeout_capture.ffmpeg import FfmpegMissingError, require_ffmpeg
from stakeout_capture.live import run_worker
from stakeout_capture.record import RecordError, record_replay_set
from stakeout_capture.replay import (
    Pace,
    ReplayMediaError,
    ReplayRunIdTakenError,
    check_run_id,
    new_run_id,
    play_replay,
    register_replay,
)
from stakeout_capture.synth import generate_source, synth_chat
from stakeout_shared.logging import configure_logging
from stakeout_shared.replays import (
    ReplayTransferError,
    check_set_name,
    pull_media,
    push_media,
    read_manifest,
)
from stakeout_shared.segments import replay_stream_id
from stakeout_shared.settings import (
    ReplayStorageSettings,
    SettingsError,
    get_replay_storage_settings,
    get_settings,
)
from stakeout_shared.storage import create_s3_client

SYNTH_NAME = "_synthetic"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stakeout-capture")
    parser.add_argument("--replays-dir", type=Path, default=Path("replays"))
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="build a replay set from a local video file")
    build.add_argument("src", type=Path)
    build.add_argument("name")
    build.add_argument("--force", action="store_true", help="rebuild an existing set")
    sub.add_parser("synth", help="build the deterministic synthetic replay set")
    replay = sub.add_parser("replay", help="play a replay set onto the bus as segments")
    replay.add_argument("name")
    replay.add_argument("--pace", choices=["realtime", "fast"], default="realtime")
    replay.add_argument("--run-id", help="re-run into an existing replay stream")
    replay.add_argument(
        "--register-only", action="store_true", help="create the run's stream and play nothing"
    )
    record = sub.add_parser("record", help="export a capture session as a replay set")
    record.add_argument("stream", type=uuid.UUID, help="the stream's id (streams.id)")
    record.add_argument("name")
    record.add_argument("--capture-id", help="the session to record (default: the longest)")
    record.add_argument("--force", action="store_true", help="replace an existing set")
    clean = sub.add_parser("clean", help="list replay runs and delete them with --yes")
    clean.add_argument("--older-than", help="only runs untouched for this long: 7d, 12h, 90m")
    clean.add_argument("--set", dest="set_name", help="only runs of this replay set")
    clean.add_argument("--run-id", help="only this run")
    clean.add_argument("--yes", action="store_true", help="delete; the default only lists")
    for command, text in (
        ("push", "upload a set's media to the replay bucket"),
        ("pull", "fetch a set's media from the replay bucket and check it"),
    ):
        sub.add_parser(command, help=text).add_argument("name")
    sub.add_parser("worker", help="run the live capture worker")
    args = parser.parse_args(argv)

    if args.command == "worker":
        return _worker()
    if args.command in ("push", "pull"):
        return _transfer(args.command, args.replays_dir, args.name)
    if args.command == "replay":
        return _replay(args.replays_dir / args.name, args.pace, args.run_id, args.register_only)
    if args.command == "clean":
        return _clean(args.older_than, args.set_name, args.run_id, args.yes)
    if args.command == "record":
        return _record(args.stream, args.name, args.replays_dir, args.capture_id, args.force)
    try:
        require_ffmpeg()
        if args.command == "build":
            if not args.src.is_file():
                print(f"error: {args.src} is not a file", file=sys.stderr)
                return 1
            set_dir = build_replay_set(args.src, args.name, args.replays_dir, force=args.force)
        else:
            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "synthetic.mp4"
                generate_source(src)
                set_dir = build_replay_set(
                    src,
                    SYNTH_NAME,
                    args.replays_dir,
                    origin="synthetic:lavfi",
                    force=True,
                    chat=("synthetic", synth_chat()),
                )
    except (FfmpegMissingError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(set_dir)
    return 0


def _transfer(command: str, replays_dir: Path, name: str) -> int:
    move = push_media if command == "push" else pull_media

    async def run(storage: ReplayStorageSettings, set_dir: Path) -> int:
        manifest = read_manifest(set_dir)
        async with create_s3_client(storage) as client:
            return await move(client, storage.bucket, set_dir, manifest)

    try:
        set_dir = replays_dir / check_set_name(name)
        count = asyncio.run(run(get_replay_storage_settings(), set_dir))
    except ClientError as exc:
        print(f"error: the replay bucket refused the request: {exc}", file=sys.stderr)
        return 1
    except (SettingsError, ReplayTransferError, ValueError, OSError, BotoCoreError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{command}ed {count} files of {name}")
    return 0


def _worker() -> int:
    try:
        settings = get_settings()
        require_ffmpeg()
    except (SettingsError, FfmpegMissingError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    configure_logging()
    asyncio.run(run_worker(settings))
    return 0


def _replay(set_dir: Path, pace: Pace, run_id: str | None, register_only: bool) -> int:
    try:
        settings = get_settings()
        run_id = check_run_id(run_id or new_run_id())
        manifest = read_manifest(set_dir)
    except (SettingsError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    configure_logging()
    print(replay_stream_id(manifest.name, run_id), flush=True)
    if register_only:
        asyncio.run(register_replay(set_dir, settings, run_id=run_id))
        return 0
    try:
        asyncio.run(play_replay(set_dir, settings, run_id=run_id, pace=pace))
    except (ReplayMediaError, ReplayRunIdTakenError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _clean(older_than: str | None, set_name: str | None, run_id: str | None, yes: bool) -> int:
    try:
        settings = get_settings()
        age = parse_older_than(older_than) if older_than else None
    except (SettingsError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    configure_logging()
    return asyncio.run(
        run_clean(settings, older_than=age, set_name=set_name, run_id=run_id, yes=yes)
    )


def _record(
    stream: uuid.UUID, name: str, replays_dir: Path, capture_id: str | None, force: bool
) -> int:
    try:
        settings = get_settings()
    except SettingsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    configure_logging()
    try:
        set_dir = asyncio.run(
            record_replay_set(
                settings, stream, name, replays_dir, capture_id=capture_id, force=force
            )
        )
    except RecordError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(set_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
