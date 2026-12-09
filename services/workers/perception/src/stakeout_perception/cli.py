import argparse
import asyncio
import sys
from collections.abc import Sequence

from stakeout_perception.chat.worker import run_chat_worker
from stakeout_perception.stt import run_worker
from stakeout_shared.logging import configure_logging
from stakeout_shared.models import ModelConfigError
from stakeout_shared.settings import SettingsError, get_settings


def parse_command(argv: Sequence[str]) -> str:
    parser = argparse.ArgumentParser(prog="stakeout-perception")
    parser.add_argument(
        "command", nargs="?", choices=["stt", "chat"], default="stt", help="default: stt"
    )
    return str(parser.parse_args(argv).command)


def main() -> int:
    command = parse_command(sys.argv[1:])
    try:
        settings = get_settings()
    except SettingsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    configure_logging()
    try:
        asyncio.run(run_chat_worker(settings) if command == "chat" else run_worker(settings))
    except ModelConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
