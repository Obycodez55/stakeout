import pytest

from stakeout_capture.replay import check_run_id, frames_in, new_run_id, pace_delay
from stakeout_shared.replays import FrameEntry


def test_fast_pace_never_waits() -> None:
    assert pace_delay("fast", 100.0, 0.0) == 0.0


def test_realtime_waits_until_the_segment_is_due() -> None:
    assert pace_delay("realtime", 10.0, 7.5) == 2.5


def test_realtime_does_not_wait_when_behind() -> None:
    assert pace_delay("realtime", 10.0, 12.0) == 0.0


def frame(t: float) -> FrameEntry:
    return FrameEntry(stream_time=t, reason="scheduled", file=f"media/frames/{round(t * 1000)}.jpg")


def test_a_frame_belongs_to_the_segment_containing_it() -> None:
    frames = [frame(0.0), frame(4.999), frame(5.0), frame(12.0)]
    assert [f.stream_time for f in frames_in(frames, 0.0, 5.0)] == [0.0, 4.999]
    assert [f.stream_time for f in frames_in(frames, 5.0, 5.0)] == [5.0]
    assert [f.stream_time for f in frames_in(frames, 10.0, 2.5)] == [12.0]


def test_generated_run_ids_are_valid_and_unique() -> None:
    a, b = new_run_id(), new_run_id()
    assert a != b
    assert check_run_id(a) == a


@pytest.mark.parametrize("bad", ["", "a:b", "a/b", "a b"])
def test_run_ids_that_would_break_keys_or_ids_are_rejected(bad: str) -> None:
    with pytest.raises(ValueError):
        check_run_id(bad)
