import wave
from pathlib import Path

import numpy as np
import pytest

from stakeout_perception.vad import SpeechDetector


@pytest.fixture(scope="module")
def detector() -> SpeechDetector:
    return SpeechDetector()


def test_silence_has_no_speech(detector: SpeechDetector) -> None:
    assert detector.speech_seconds(np.zeros(80_000, dtype=np.float32)) == 0.0


def test_steady_noise_has_no_speech(detector: SpeechDetector) -> None:
    noise = np.random.default_rng(0).normal(0, 0.05, 80_000).astype(np.float32)
    assert detector.speech_seconds(noise) < 0.5


def test_a_spoken_sentence_is_speech(detector: SpeechDetector) -> None:
    with wave.open(str(Path(__file__).with_name("speech.wav"))) as w:
        frames = w.readframes(w.getnframes())
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768
    assert detector.speech_seconds(samples) > 1.5


def test_a_partial_window_is_padded(detector: SpeechDetector) -> None:
    assert detector.speech_seconds(np.zeros(1_000, dtype=np.float32)) == 0.0
