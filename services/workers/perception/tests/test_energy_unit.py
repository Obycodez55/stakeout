import numpy as np
import pytest

from stakeout_perception.energy import FLOOR_DB, measure

RATE = 16_000


def test_a_full_scale_square_wave_is_zero_dbfs() -> None:
    samples = np.ones(5 * RATE, dtype=np.float32)
    rms, peak = measure(samples, RATE)
    assert rms == pytest.approx([0.0] * 5)
    assert peak == pytest.approx(0.0)


def test_half_amplitude_is_six_db_down() -> None:
    rms, peak = measure(np.full(5 * RATE, -0.5, dtype=np.float32), RATE)
    assert rms == pytest.approx([-6.0206] * 5, abs=1e-3)
    assert peak == pytest.approx(-6.0206, abs=1e-3)


def test_a_sine_is_three_db_below_its_peak() -> None:
    t = np.arange(RATE) / RATE
    rms, peak = measure(np.sin(2 * np.pi * 440 * t).astype(np.float32), RATE)
    assert rms == pytest.approx([-3.0103], abs=1e-3)
    assert peak == pytest.approx(0.0, abs=1e-3)


def test_silence_is_floored_at_minus_90() -> None:
    assert FLOOR_DB == -90.0
    assert measure(np.zeros(5 * RATE, dtype=np.float32), RATE) == ([-90.0] * 5, -90.0)


def test_a_signal_below_the_floor_is_floored() -> None:
    rms, peak = measure(np.full(RATE, 1e-6, dtype=np.float32), RATE)
    assert (rms, peak) == ([-90.0], -90.0)


def test_each_second_is_measured_on_its_own() -> None:
    samples = np.zeros(5 * RATE, dtype=np.float32)
    samples[2 * RATE : 3 * RATE] = 0.1
    rms, peak = measure(samples, RATE)
    assert rms == pytest.approx([-90.0, -90.0, -20.0, -90.0, -90.0], abs=1e-3)
    assert peak == pytest.approx(-20.0, abs=1e-3)


def test_a_short_last_chunk_has_fewer_values() -> None:
    samples = np.concatenate(
        [np.full(2 * RATE, 0.1, dtype=np.float32), np.full(RATE // 2, 0.01, dtype=np.float32)]
    )
    rms, _ = measure(samples, RATE)
    assert rms == pytest.approx([-20.0, -20.0, -40.0], abs=1e-3)


def test_no_samples_gives_no_values() -> None:
    assert measure(np.zeros(0, dtype=np.float32), RATE) == ([], -90.0)
