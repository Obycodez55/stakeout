import pytest
from pydantic import ValidationError

from stakeout_contracts import CaptureEnded, CaptureRequested

REQUESTED = {
    "request_id": "0193b0d0-0000-7000-8000-000000000000",
    "stream_id": "yt:4t4AQ15yj1M",
    "media_url": "https://www.youtube.com/watch?v=4t4AQ15yj1M",
    "broadcast_started_at": "2026-11-03T18:00:39Z",
}
ENDED = {
    "stream_id": "yt:4t4AQ15yj1M",
    "capture_id": "cap-1",
    "last_seq": 7,
    "reason": "kill_switch",
}


def test_capture_requested_parses_with_and_without_a_broadcast_start() -> None:
    assert CaptureRequested.model_validate(REQUESTED).broadcast_started_at is not None
    without = {k: v for k, v in REQUESTED.items() if k != "broadcast_started_at"}
    assert CaptureRequested.model_validate(without).broadcast_started_at is None


def test_capture_ended_accepts_unknown_reasons_and_fields() -> None:
    ended = CaptureEnded.model_validate({**ENDED, "reason": "moon_phase", "extra": 1})
    assert ended.reason == "moon_phase"


def test_capture_ended_without_segments_has_no_last_seq() -> None:
    assert CaptureEnded.model_validate({**ENDED, "last_seq": None}).last_seq is None
    assert (
        CaptureEnded.model_validate({k: v for k, v in ENDED.items() if k != "last_seq"}).last_seq
        is None
    )


@pytest.mark.parametrize("field", ["request_id", "stream_id", "media_url"])
def test_capture_requested_requires_its_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        CaptureRequested.model_validate({k: v for k, v in REQUESTED.items() if k != field})


@pytest.mark.parametrize(
    "data",
    [
        {k: v for k, v in ENDED.items() if k != "reason"},
        {k: v for k, v in ENDED.items() if k != "capture_id"},
        {**ENDED, "last_seq": -1},
    ],
)
def test_capture_ended_closed_facts_are_strict(data: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CaptureEnded.model_validate(data)
