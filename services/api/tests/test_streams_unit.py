from datetime import UTC, datetime, timedelta

from stakeout_api.streams import capture_state
from stakeout_shared.db import CaptureSession

NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)


def session(**fields: object) -> CaptureSession:
    return CaptureSession(id="cap-1", source="server", started_at=NOW, **fields)


def test_no_open_session_means_no_capture() -> None:
    assert capture_state(None, NOW) == ("none", None, None)


def test_a_recent_heartbeat_means_capturing() -> None:
    beat = NOW - timedelta(seconds=30)
    assert capture_state(session(last_heartbeat_at=beat), NOW) == ("capturing", "cap-1", beat)


def test_a_heartbeat_older_than_30_seconds_means_stalled() -> None:
    beat = NOW - timedelta(seconds=30, milliseconds=1)
    assert capture_state(session(last_heartbeat_at=beat), NOW) == ("stalled", "cap-1", beat)


def test_a_session_without_a_heartbeat_counts_from_its_start() -> None:
    fresh = CaptureSession(id="cap-1", source="server", started_at=NOW - timedelta(seconds=10))
    old = CaptureSession(id="cap-1", source="server", started_at=NOW - timedelta(seconds=31))
    assert capture_state(fresh, NOW) == ("capturing", "cap-1", None)
    assert capture_state(old, NOW) == ("stalled", "cap-1", None)
