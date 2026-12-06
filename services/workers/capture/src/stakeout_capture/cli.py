import argparse
import sys
import tempfile
from pathlib import Path

from stakeout_capture.build import build_replay_set
from stakeout_capture.ffmpeg import FfmpegMissingError, require_ffmpeg
from stakeout_capture.synth import generate_source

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
    args = parser.parse_args(argv)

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
                    src, SYNTH_NAME, args.replays_dir, origin="synthetic:lavfi", force=True
                )
    except (FfmpegMissingError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(set_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
