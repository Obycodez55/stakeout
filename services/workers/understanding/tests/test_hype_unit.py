from dataclasses import replace

import pytest

from stakeout_shared.settings import HypeSettings
from stakeout_understanding.hype import (
    WindowSignals,
    baseline_starts,
    ripe_through,
    robust_z,
    score_from_z,
    score_window,
    score_windows,
    sigmoid_score,
    warmed_up,
)

HYPE = HypeSettings()


def test_robust_z_uses_median_and_mad() -> None:
    baseline = [1.0, 2.0, 3.0, 4.0, 5.0]
    z = robust_z(5.0, baseline, epsilon=0.0, low=-3, high=6)
    assert z == pytest.approx((5.0 - 3.0) / (1.4826 * 1.0))


def test_robust_z_is_clipped_to_the_range() -> None:
    baseline = [10.0, 11.0, 10.0, 11.0, 10.0]
    assert robust_z(1000.0, baseline, epsilon=0.1, low=-3, high=6) == 6
    assert robust_z(-1000.0, baseline, epsilon=0.1, low=-3, high=6) == -3


def test_robust_z_survives_a_flat_baseline() -> None:
    z = robust_z(2.0, [1.0] * 10, epsilon=0.1, low=-3, high=6)
    assert z == pytest.approx(6)
    assert robust_z(1.0, [1.0] * 10, epsilon=0.1, low=-3, high=6) == 0


def test_one_spike_does_not_move_the_baseline() -> None:
    quiet = [4.0, 5.0, 6.0, 5.0, 4.0, 6.0, 5.0, 5.0, 4.0, 6.0]
    with_spike = [*quiet, 500.0]
    a = robust_z(8.0, quiet, epsilon=0.1, low=-3, high=6)
    b = robust_z(8.0, with_spike, epsilon=0.1, low=-3, high=6)
    assert b == pytest.approx(a, rel=0.3)


def test_sigmoid_mapping() -> None:
    assert sigmoid_score(0.0, 1.5, 0.75) == 12
    assert sigmoid_score(1.5, 1.5, 0.75) == 50
    assert sigmoid_score(3.5, 1.5, 0.75) >= 90
    assert sigmoid_score(-3.0, 1.5, 0.75) <= 1
    assert sigmoid_score(100.0, 1.5, 0.75) == 100


def test_missing_signals_rescale_the_remaining_weights() -> None:
    weights = HYPE.weights.model_dump()
    full = score_from_z(
        {name: 2.0 for name in weights}, weights, HYPE.sigmoid_center, HYPE.sigmoid_scale
    )
    partial = score_from_z(
        {"chat_rate": 2.0, "audio_energy": 2.0},
        weights,
        HYPE.sigmoid_center,
        HYPE.sigmoid_scale,
    )
    assert full is not None
    assert partial is not None
    assert sum(c["weight"] for c in partial.components.values()) == pytest.approx(1.0)
    assert partial.components["chat_rate"]["weight"] == pytest.approx(0.35 / 0.60)
    assert partial.score == full.score


def test_a_missing_signal_is_not_a_zero() -> None:
    weights = HYPE.weights.model_dump()
    without = score_from_z({"chat_rate": 3.0}, weights, HYPE.sigmoid_center, HYPE.sigmoid_scale)
    with_zero = score_from_z(
        {"chat_rate": 3.0, "audio_energy": 0.0}, weights, HYPE.sigmoid_center, HYPE.sigmoid_scale
    )
    assert without is not None
    assert with_zero is not None
    assert without.score > with_zero.score


def test_no_signals_means_no_point() -> None:
    weights = HYPE.weights.model_dump()
    assert score_from_z({}, weights, HYPE.sigmoid_center, HYPE.sigmoid_scale) is None
    assert score_window(WindowSignals(), [WindowSignals()] * 20, HYPE) is None


def quiet(i: int) -> WindowSignals:
    return WindowSignals(
        chat_rate=0.2 + 0.05 * (i % 3),
        chat_counts={"lol": 1 + i % 2, "gg": 1},
        audio_energy=-40.0 - (i % 4),
        moment_density=float(i % 2),
        speech_pace=2.0 + 0.2 * (i % 3),
    )


def test_a_window_far_above_its_baseline_scores_high_and_an_ordinary_one_low() -> None:
    baseline = [quiet(i) for i in range(30)]
    spike = WindowSignals(
        chat_rate=4.0,
        chat_counts={"lol": 30, "gg": 2},
        audio_energy=-20.0,
        moment_density=3.0,
        speech_pace=5.0,
    )
    hot = score_window(spike, baseline, HYPE)
    calm = score_window(quiet(31), baseline, HYPE)
    assert hot is not None
    assert calm is not None
    assert hot.score >= 90
    assert calm.score <= 30
    assert set(hot.components) == {
        "chat_rate",
        "chat_burst",
        "audio_energy",
        "moment_density",
        "speech_pace",
    }
    assert set(hot.components["chat_rate"]) == {"raw", "z", "weight"}


def test_chat_burst_is_scored_against_that_tokens_own_history() -> None:
    baseline = [
        WindowSignals(chat_rate=1.0, chat_counts={"lol": 20 + i % 3, "rare": 0}) for i in range(20)
    ]
    steady = WindowSignals(chat_rate=1.0, chat_counts={"lol": 21})
    surge = WindowSignals(chat_rate=1.0, chat_counts={"lol": 60})
    new_token = WindowSignals(chat_rate=1.0, chat_counts={"rare": 20, "lol": 1})
    a = score_window(steady, baseline, HYPE)
    b = score_window(surge, baseline, HYPE)
    c = score_window(new_token, baseline, HYPE)
    assert a is not None
    assert b is not None
    assert c is not None
    assert a.components["chat_burst"]["raw"] == 21
    assert abs(a.components["chat_burst"]["z"]) < 1
    assert b.components["chat_burst"]["z"] == 6
    assert c.components["chat_burst"]["z"] == 6


def test_a_window_with_no_messages_has_a_zero_burst() -> None:
    baseline = [quiet(i) for i in range(20)]
    silent = WindowSignals(chat_rate=0.0, chat_counts={})
    point = score_window(silent, baseline, HYPE)
    assert point is not None
    assert point.components["chat_burst"]["raw"] == 0
    assert point.components["chat_burst"]["z"] == 0


def test_a_signal_with_too_little_history_is_dropped() -> None:
    thin = [WindowSignals(chat_rate=0.2, audio_energy=-40.0 - i % 3) for i in range(3)]
    thin += [WindowSignals(audio_energy=-40.0 - i % 3) for i in range(20)]
    point = score_window(WindowSignals(chat_rate=5.0, audio_energy=-30.0), thin, HYPE)
    assert point is not None
    assert set(point.components) == {"audio_energy"}
    assert point.components["audio_energy"]["weight"] == pytest.approx(1.0)


def test_windows_ripen_thirty_seconds_after_they_end() -> None:
    assert ripe_through(39.9, HYPE) == -10
    assert ripe_through(40.0, HYPE) == 0
    assert ripe_through(49.0, HYPE) == 0
    assert ripe_through(50.0, HYPE) == 10
    assert ripe_through(219.0, HYPE) == 170
    assert ripe_through(220.0, HYPE) == 180


def test_no_points_until_eighteen_windows_of_baseline() -> None:
    assert not warmed_up(0, 160, HYPE)
    assert warmed_up(0, 170, HYPE)
    assert warmed_up(60, 230, HYPE)
    assert not warmed_up(60, 220, HYPE)


def test_the_first_eighteen_windows_share_the_warm_up_baseline() -> None:
    assert list(baseline_starts(0, 0, HYPE)) == list(range(0, 180, 10))
    assert list(baseline_starts(170, 0, HYPE)) == list(range(0, 180, 10))
    assert list(baseline_starts(180, 0, HYPE)) == list(range(0, 180, 10))
    assert list(baseline_starts(400, 0, HYPE)) == list(range(0, 400, 10))
    assert list(baseline_starts(2000, 0, HYPE)) == list(range(800, 2000, 10))


def test_score_windows_backfills_the_warm_up_and_uses_the_rolling_baseline_after() -> None:
    signals = {i * 10: quiet(i) for i in range(25)}
    signals[200] = WindowSignals(
        chat_rate=4.0,
        chat_counts={"lol": 40},
        audio_energy=-15.0,
        moment_density=4.0,
        speech_pace=6.0,
    )
    points = score_windows(signals, 0, list(range(0, 250, 10)), HYPE)
    assert sorted(points) == list(range(0, 250, 10))
    assert points[200].score >= 90
    assert max(p.score for w, p in points.items() if w != 200) < 50


def test_score_windows_skips_windows_with_no_signal() -> None:
    signals = {i * 10: quiet(i) for i in range(20)}
    signals[50] = WindowSignals()
    points = score_windows(signals, 0, list(range(0, 200, 10)), HYPE)
    assert 50 not in points
    assert len(points) == 19


def test_one_moment_on_a_quiet_stream_does_not_read_as_a_peak() -> None:
    quiet = [WindowSignals(chat_rate=2.0, audio_energy=-40.0, moment_density=0.0)] * 20
    current = WindowSignals(chat_rate=2.0, audio_energy=-40.0, moment_density=1.0)
    point = score_window(current, quiet, HYPE)
    assert point is not None
    assert point.components["moment_density"]["z"] == pytest.approx(1.0 / HYPE.count_epsilon)
    assert point.score < 70


def test_the_hype_window_must_be_a_multiple_of_the_chat_window() -> None:
    with pytest.raises(ValueError, match="multiple"):
        HypeSettings(window_seconds=15)


def chat(people: int, *, minute: int | None = None, twenty: int | None = 200) -> WindowSignals:
    return WindowSignals(
        chat_rate=people / HYPE.window_seconds,
        chat_counts={"lol": people},
        people_60s=minute,
        people_20m=twenty,
    )


def rate_z(signals: dict[int, WindowSignals], w: int) -> float:
    return score_windows(signals, 0, [w], HYPE)[w].components["chat_rate"]["z"]


def busy_history(early: int, recent: int, now: int) -> dict[int, WindowSignals]:
    signals = {i * 10: chat(early + i % 7 * 5) for i in range(114)}
    signals |= {i * 10: chat(recent + i % 2) for i in range(114, 120)}
    signals[1200] = chat(now)
    return signals


def test_a_burst_after_a_calm_minute_counts_even_when_the_last_twenty_were_louder() -> None:
    signals = busy_history(early=25, recent=10, now=45)
    assert rate_z(signals, 1200) == HYPE.clip_high


def test_the_higher_of_the_two_comparisons_is_used() -> None:
    signals = busy_history(early=5, recent=60, now=62)
    assert rate_z(signals, 1200) > 2


@pytest.mark.parametrize(("people", "counts"), [(8, True), (7, False)])
def test_the_one_minute_comparison_needs_eight_people(people: int, counts: bool) -> None:
    signals = {i * 10: chat(6 + i % 5 * 4) for i in range(114)}
    signals |= {i * 10: chat(4) for i in range(114, 120)}
    signals[1200] = chat(people)
    assert (rate_z(signals, 1200) > 2) is counts


def slow_history(minute_now: int, *, minute_before: int = 6) -> dict[int, WindowSignals]:
    signals = {i * 10: chat(1 + i % 2, minute=minute_before + i // 6 % 2) for i in range(120)}
    signals[1200] = chat(2, minute=minute_now)
    return signals


def test_a_slow_chat_is_counted_over_the_last_minute() -> None:
    signals = slow_history(20)
    point = score_windows(signals, 0, [1200], HYPE)[1200]
    assert point.components["chat_rate"]["z"] == HYPE.clip_high
    assert point.components["chat_rate"]["raw"] == pytest.approx(20 / 60)
    assert point.components["chat_burst"]["raw"] == 2


def test_a_slow_chat_ignores_one_extra_person_in_ten_seconds() -> None:
    signals = slow_history(7)
    signals[1200] = chat(3, minute=7)
    assert rate_z(signals, 1200) < 1


@pytest.mark.parametrize(("people", "raises"), [(5, True), (4, False)])
def test_a_slow_chat_needs_five_people_in_the_minute_to_raise_the_score(
    people: int, raises: bool
) -> None:
    signals = slow_history(people, minute_before=1)
    assert (rate_z(signals, 1200) > 0) is raises


def test_a_chat_with_a_median_of_four_people_is_not_slow() -> None:
    signals = {i * 10: chat(4, minute=10) for i in range(120)}
    signals[1200] = chat(4, minute=60)
    assert rate_z(signals, 1200) == 0


def test_fewer_than_five_people_in_twenty_minutes_drops_both_chat_signals() -> None:
    baseline = [
        WindowSignals(chat_rate=0.1, chat_counts={"lol": 1}, audio_energy=-40.0 - i % 3)
        for i in range(20)
    ]
    current = WindowSignals(
        chat_rate=0.4, chat_counts={"lol": 30}, audio_energy=-20.0, people_20m=4
    )
    point = score_window(current, baseline, HYPE)
    assert point is not None
    assert set(point.components) == {"audio_energy"}
    five = replace(current, people_20m=5)
    point = score_window(five, baseline, HYPE)
    assert point is not None
    assert set(point.components) == {"audio_energy", "chat_rate", "chat_burst"}


def test_without_the_new_counts_a_slow_chat_is_scored_on_ten_second_counts() -> None:
    signals = {i * 10: chat(1 + i % 2, twenty=None) for i in range(120)}
    signals[1200] = chat(6, twenty=None)
    point = score_windows(signals, 0, [1200], HYPE)[1200]
    assert point.components["chat_rate"]["z"] > 2
    assert point.components["chat_rate"]["raw"] == pytest.approx(0.6)


def test_a_slow_chat_with_too_few_earlier_minutes_falls_back_to_ten_second_counts() -> None:
    signals = {i * 10: chat(1 + i % 2, minute=6) for i in range(40)}
    signals[400] = chat(6, minute=20)
    point = score_windows(signals, 0, [400], HYPE)[400]
    assert point.components["chat_rate"]["raw"] == pytest.approx(0.6)
