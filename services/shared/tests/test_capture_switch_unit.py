from stakeout_shared.capture_switch import resolve_switches
from stakeout_shared.settings import CaptureSettings, PlatformCaptureSettings, ServerCaptureSettings

DEFAULTS = CaptureSettings()
TWITCH_OFF = CaptureSettings(
    server=ServerCaptureSettings(twitch=PlatformCaptureSettings(enabled=False))
)


def test_every_platform_is_on_by_default() -> None:
    assert resolve_switches(DEFAULTS, {}) == {
        "youtube": True,
        "twitch": True,
        "hls": True,
        "browser": True,
    }


def test_settings_set_the_defaults() -> None:
    assert resolve_switches(TWITCH_OFF, {})["twitch"] is False


def test_a_redis_override_wins_over_settings() -> None:
    states = resolve_switches(TWITCH_OFF, {b"twitch": b"on", b"youtube": b"off"})
    assert states == {"youtube": False, "twitch": True, "hls": True, "browser": True}


def test_an_unrecognized_override_falls_back_to_the_default() -> None:
    assert resolve_switches(TWITCH_OFF, {"twitch": "maybe", "hls": "OFF"}) == {
        "youtube": True,
        "twitch": False,
        "hls": True,
        "browser": True,
    }
