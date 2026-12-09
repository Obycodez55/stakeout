from stakeout_capture.frames import (
    SCENE_CHANGE,
    SCHEDULED,
    FramePick,
    pick_window,
    scheduled_times_ms,
    select_frames,
    spaced_scene_times_ms,
)


def test_scheduled_every_interval_from_zero() -> None:
    assert scheduled_times_ms(60_000, 20_000) == [0, 20_000, 40_000]
    assert scheduled_times_ms(40_000, 20_000) == [0, 20_000]


def test_scene_frames_keep_minimum_gap_from_last_kept() -> None:
    assert spaced_scene_times_ms([5000, 6000, 7000, 7500, 9000], 60_000, 2000) == [5000, 7000, 9000]


def test_scene_frames_sorted_and_clipped_to_duration() -> None:
    assert spaced_scene_times_ms([30_000, -5, 10_000, 70_000], 60_000, 2000) == [10_000, 30_000]


def test_scheduled_frame_dropped_within_gap_of_scene_frame() -> None:
    picks = select_frames(60_000, [19_000, 45_000], interval_ms=20_000, min_gap_ms=2000)
    assert picks == [
        FramePick(0, SCHEDULED),
        FramePick(19_000, SCENE_CHANGE),
        FramePick(40_000, SCHEDULED),
        FramePick(45_000, SCENE_CHANGE),
    ]


def test_scheduled_frame_kept_at_exactly_the_gap() -> None:
    picks = select_frames(30_000, [18_000], interval_ms=20_000, min_gap_ms=2000)
    assert FramePick(20_000, SCHEDULED) in picks


def test_no_scenes_gives_only_scheduled() -> None:
    picks = select_frames(45_000, [], interval_ms=20_000, min_gap_ms=2000)
    assert [p.reason for p in picks] == [SCHEDULED] * 3


def test_a_window_keeps_only_its_own_scene_frames() -> None:
    picks = pick_window([], [4_000, 9_000, 14_000], start_ms=5_000, end_ms=10_000, min_gap_ms=2000)
    assert picks == [FramePick(9_000, SCENE_CHANGE)]


def test_a_window_spaces_scene_frames_from_the_last_one_before_it() -> None:
    picks = pick_window(
        [],
        [5_500, 8_000],
        start_ms=5_000,
        end_ms=10_000,
        min_gap_ms=2000,
        previous_scene_ms=4_000,
    )
    assert picks == [FramePick(8_000, SCENE_CHANGE)]


def test_a_window_drops_a_scheduled_frame_near_a_scene_frame_before_it() -> None:
    picks = pick_window(
        [20_500, 23_000],
        [],
        start_ms=20_000,
        end_ms=25_000,
        min_gap_ms=2000,
        previous_scene_ms=19_000,
    )
    assert picks == [FramePick(23_000, SCHEDULED)]


def test_a_window_keeps_scheduled_frames_at_their_own_times() -> None:
    picks = pick_window([20_300], [22_000], start_ms=20_000, end_ms=25_000, min_gap_ms=2000)
    assert picks == [FramePick(22_000, SCENE_CHANGE)]
    picks = pick_window([20_300], [24_000], start_ms=20_000, end_ms=25_000, min_gap_ms=2000)
    assert picks == [FramePick(20_300, SCHEDULED), FramePick(24_000, SCENE_CHANGE)]
