import uuid
from datetime import UTC, datetime, timedelta

import pytest

from stakeout_api.errors import ApiError
from stakeout_api.streams import capture_state
from stakeout_api.timeline import decode_cursor, encode_cursor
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


def test_a_cursor_round_trips_and_is_url_safe() -> None:
    moment_id = uuid.uuid4()
    cursor = encode_cursor(3637.123456789, moment_id)
    assert cursor.isascii()
    assert not set(cursor) & set("=+/ ")
    assert decode_cursor(cursor) == (3637.123456789, moment_id)


@pytest.mark.parametrize("cursor", ["", "not-a-cursor", "e30", "W10", "WzEsICJ4Il0", "WyJhIiwgMV0"])
def test_a_malformed_cursor_is_a_request_error(cursor: str) -> None:
    with pytest.raises(ApiError) as caught:
        decode_cursor(cursor)
    assert (caught.value.status, caught.value.code) == (422, "REQUEST_INVALID")
