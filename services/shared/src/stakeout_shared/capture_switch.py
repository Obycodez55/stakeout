import asyncio
import sys
from collections.abc import Mapping
from typing import Any

import structlog
from redis.asyncio import Redis

from stakeout_shared.redis import create_redis
from stakeout_shared.settings import CaptureSettings, get_settings

SWITCHES_KEY = "stakeout:capture:switches"
PLATFORMS = ("youtube", "twitch", "hls")
# every browser's capture, whatever the platform; no platform's switch stops it
BROWSER = "browser"
SWITCHES = (*PLATFORMS, BROWSER)

log = structlog.get_logger("stakeout.capture_switch")


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def resolve_switches(settings: CaptureSettings, overrides: Mapping[Any, Any]) -> dict[str, bool]:
    states: dict[str, bool] = {}
    values = {_text(k): _text(v) for k, v in overrides.items()}
    for platform in SWITCHES:
        states[platform] = platform == BROWSER or getattr(settings.server, platform).enabled
        value = values.get(platform)
        if value in ("on", "off"):
            states[platform] = value == "on"
        elif value is not None:
            log.warning("capture_switch.invalid_value", platform=platform, value=value)
    return states


async def capture_switches(redis: Redis, settings: CaptureSettings) -> dict[str, bool]:
    return resolve_switches(settings, await redis.hgetall(SWITCHES_KEY))


async def capture_enabled(redis: Redis, settings: CaptureSettings, platform: str) -> bool:
    return (await capture_switches(redis, settings)).get(platform, True)


async def set_switch(redis: Redis, platform: str, state: str) -> None:
    if platform not in SWITCHES:
        raise ValueError(f"unknown platform {platform!r}; expected one of {', '.join(SWITCHES)}")
    if state == "clear":
        await redis.hdel(SWITCHES_KEY, platform)
    elif state in ("on", "off"):
        await redis.hset(SWITCHES_KEY, platform, state)
    else:
        raise ValueError(f"unknown state {state!r}; expected on, off or clear")


async def _set_configured(platform: str, state: str) -> dict[str, bool]:
    settings = get_settings()
    redis = create_redis(settings.redis)
    try:
        await set_switch(redis, platform, state)
        return await capture_switches(redis, settings.capture)
    finally:
        await redis.aclose()


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit("usage: just capture-switch <platform> on|off|clear")
    try:
        states = asyncio.run(_set_configured(sys.argv[1], sys.argv[2]))
    except ValueError as exc:
        sys.exit(f"error: {exc}")
    print("  ".join(f"{p}={'on' if on else 'off'}" for p, on in states.items()))


if __name__ == "__main__":
    main()
