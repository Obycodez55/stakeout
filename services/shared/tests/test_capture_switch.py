from collections.abc import AsyncIterator
from typing import Any

import pytest

from stakeout_shared.capture_switch import capture_enabled, capture_switches, set_switch
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import Settings

pytestmark = pytest.mark.integration


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Any]:
    client = create_redis(settings.redis)
    yield client
    await client.aclose()


async def test_off_on_and_clear(settings: Settings, redis: Any) -> None:
    await set_switch(redis, "youtube", "off")
    assert await capture_enabled(redis, settings.capture, "youtube") is False

    await set_switch(redis, "youtube", "on")
    assert await capture_enabled(redis, settings.capture, "youtube") is True

    await set_switch(redis, "youtube", "off")
    await set_switch(redis, "youtube", "clear")
    assert await capture_switches(redis, settings.capture) == {
        "youtube": True,
        "twitch": True,
        "hls": True,
        "browser": True,
    }


async def test_browser_capture_has_its_own_switch(settings: Settings, redis: Any) -> None:
    await set_switch(redis, "browser", "off")
    states = await capture_switches(redis, settings.capture)
    assert states["browser"] is False
    assert states["youtube"] is True


async def test_a_flushed_redis_falls_back_to_settings(settings: Settings, redis: Any) -> None:
    await set_switch(redis, "hls", "off")
    await redis.flushdb()
    assert await capture_enabled(redis, settings.capture, "hls") is True


@pytest.mark.parametrize(("platform", "state"), [("vimeo", "off"), ("youtube", "paused")])
async def test_bad_arguments_are_refused(redis: Any, platform: str, state: str) -> None:
    with pytest.raises(ValueError):
        await set_switch(redis, platform, state)
