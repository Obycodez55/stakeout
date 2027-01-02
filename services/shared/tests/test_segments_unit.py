import io
import uuid
import wave

import pytest

from stakeout_shared.segments import (
    audio_key,
    frame_key,
    key_prefix,
    replay_stream_id,
    segment_message_id,
    wav_audio,
)


def wav_bytes(samples: int, rate: int = 16000, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * samples * channels)
    return buf.getvalue()


def test_replay_keys_live_under_the_set_and_run() -> None:
    stream_id = replay_stream_id("_synthetic", "run1")
    assert stream_id == "replay:_synthetic:run1"
    prefix = key_prefix(stream_id, "file", "run1")
    assert prefix == "replay/_synthetic/run1"
    assert audio_key(prefix, 7) == "replay/_synthetic/run1/audio/7.wav"
    assert frame_key(prefix, 20.0) == "replay/_synthetic/run1/frames/20000.jpg"
    assert frame_key(prefix, 12.3456) == "replay/_synthetic/run1/frames/12346.jpg"


def test_set_names_may_contain_colons() -> None:
    stream_id = replay_stream_id("a:b", "r")
    assert key_prefix(stream_id, "file", "r") == "replay/a:b/r"


def test_message_id_is_stream_capture_and_seq() -> None:
    assert segment_message_id("replay:s:r", "r", 3) == "replay:s:r:r:3"


@pytest.mark.parametrize(
    ("stream_id", "capture_id"),
    [("yt:abc", "r"), ("replay:s:other", "r"), ("replay::r", "r")],
)
def test_file_source_rejects_a_stream_id_that_is_not_its_replay(
    stream_id: str, capture_id: str
) -> None:
    with pytest.raises(ValueError):
        key_prefix(stream_id, "file", capture_id)


def test_a_source_without_a_key_layout_is_rejected() -> None:
    with pytest.raises(ValueError, match="webcam"):
        key_prefix("yt:abc", "webcam", "c1")


def test_browser_sound_is_kept_where_server_sound_is() -> None:
    pk = uuid.UUID("0193b0d0-0000-7000-8000-000000000001")
    assert key_prefix("yt:abc", "extension", "cap-1", pk) == f"live/{pk}/cap-1"


def test_live_keys_live_under_the_stream_uuid_and_capture() -> None:
    pk = uuid.UUID("0193b0d0-0000-7000-8000-000000000001")
    prefix = key_prefix("yt:abc", "server", "cap-1", pk)
    assert prefix == f"live/{pk}/cap-1"
    assert audio_key(prefix, 3) == f"live/{pk}/cap-1/audio/3.wav"
    assert frame_key(prefix, 3620.25) == f"live/{pk}/cap-1/frames/3620250.jpg"


def test_live_keys_need_the_stream_uuid() -> None:
    with pytest.raises(ValueError, match="database id"):
        key_prefix("yt:abc", "server", "cap-1")


def test_wav_audio_reads_rate_and_duration_from_the_header() -> None:
    audio = wav_audio("s3://b/k", wav_bytes(40_000))
    assert (audio.codec, audio.sample_rate, audio.duration) == ("pcm_s16le", 16000, 2.5)


def test_wav_audio_rejects_stereo() -> None:
    with pytest.raises(ValueError, match="mono"):
        wav_audio("s3://b/k", wav_bytes(100, channels=2))
