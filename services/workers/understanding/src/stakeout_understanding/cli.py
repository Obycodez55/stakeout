import asyncio
import sys

from stakeout_shared.logging import configure_logging
from stakeout_shared.models import ModelConfigError
from stakeout_shared.settings import SettingsError, get_settings
from stakeout_understanding.worker import run_worker


def main() -> int:
    try:
        settings = get_settings()
    except SettingsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    configure_logging()
    try:
        asyncio.run(run_worker(settings))
    except ModelConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
