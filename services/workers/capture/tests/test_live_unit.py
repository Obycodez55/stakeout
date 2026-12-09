import asyncio
import io
import uuid
import wave
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from stakeout_capture.live import (
    backoff_delay,
    capture_lag,
    media_url_for,
    recent_deaths,
    stall_reason,
)
from stakeout_capture.pipeline import (
    CHUNK_BYTES,
    Pipeline,
    ffmpeg_command,
    frame_boundary,
    source_command,
    stream_time_offset,
    wav_bytes,
)
from stakeout_shared.db import Stream

START = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def test_a_chunk_is_exactly_five_seconds_of_16khz_mono_s16le() -> None:
    assert CHUNK_BYTES == 80_000 * 2


def test_offset_is_first_sample_minus_broadcast_start() -> None:
    assert stream_time_offset(START + timedelta(seconds=3723.5), START) == 3723.5


def test_offset_is_zero_without_a_broadcast_start() -> None:
    assert stream_time_offset(START, None) == 0.0


def test_offset_never_goes_negative() -> None:
    assert stream_time_offset(START - timedelta(seconds=2), START) == 0.0


@pytest.mark.parametrize(
    ("start_ms", "end_ms", "boundary"),
    [
        (0, 5000, 0),
        (5000, 10000, None),
        (15000, 20000, None),
        (20000, 25000, 20000),
        (17500, 22500, 20000),
        (40000, 40500, 40000),
    ],
)
def test_a_chunk_waits_for_the_20_second_boundary_it_contains(
    start_ms: int, end_ms: int, boundary: int | None
) -> None:
    assert frame_boundary(start_ms, end_ms) == boundary


def test_wav_bytes_wraps_pcm_as_16khz_mono() -> None:
    with wave.open(io.BytesIO(wav_bytes(b"\0\0" * 16_000)), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16_000)
        assert w.getnframes() == 16_000


def test_lag_is_wall_time_since_the_first_sample_minus_media_delivered() -> None:
    assert capture_lag(START, 50.0, START + timedelta(seconds=57.5)) == 7.5


@pytest.mark.parametrize(
    ("before", "now", "reason"),
    [
        (0, 0, "source sent no data"),
        (500, 500, "source stopped sending data"),
        (500, 900, "source is sending data but ffmpeg produced no audio"),
    ],
)
def test_a_stall_says_which_side_of_the_pipe_went_quiet(before: int, now: int, reason: str) -> None:
    assert stall_reason(before, now) == reason


def test_there_is_no_lag_before_the_first_sample() -> None:
    assert capture_lag(None, 0.0, START) == 0.0


@pytest.mark.parametrize(("deaths", "delay"), [(1, 2.0), (2, 5.0), (3, 15.0), (4, 30.0), (9, 30.0)])
def test_backoff_steps_then_holds(deaths: int, delay: float) -> None:
    assert backoff_delay(deaths) == delay


def test_deaths_older_than_ten_minutes_are_forgotten() -> None:
    deaths = deque([0.0, 100.0, 650.0])
    assert recent_deaths(deaths, 700.0) == 2
    assert list(deaths) == [100.0, 650.0]


def test_youtube_captures_read_the_watch_url_even_for_channel_links() -> None:
    stream = Stream(
        id=uuid.uuid4(),
        stream_id="yt:4t4AQ15yj1M",
        platform="youtube",
        url="https://www.youtube.com/@LofiGirl/live",
    )
    assert media_url_for(stream) == "https://www.youtube.com/watch?v=4t4AQ15yj1M"


def test_twitch_and_hls_capture_their_registered_url() -> None:
    stream = Stream(stream_id="twitch:x/1", platform="twitch", url="https://www.twitch.tv/x")
    assert media_url_for(stream) == "https://www.twitch.tv/x"


def test_youtube_goes_through_streamlink_at_720p_or_below() -> None:
    command = source_command("youtube", "https://www.youtube.com/watch?v=abc")
    assert Path(command[0]).name == "streamlink"
    assert "--stdout" in command
    assert command[-2:] == ["https://www.youtube.com/watch?v=abc", "720p60,720p,480p60,480p,best"]


def test_an_unknown_platform_has_no_pipeline() -> None:
    with pytest.raises(ValueError, match="kick"):
        source_command("kick", "https://kick.com/x")


def test_ffmpeg_writes_pcm_to_stdout_and_frames_to_the_directory(tmp_path: Path) -> None:
    command = ffmpeg_command(tmp_path)
    assert command[command.index("-f") + 1 : command.index("-f") + 3] == ["s16le", "pipe:1"]
    assert str(tmp_path / "%d.jpg") in command
    assert "select=" in command[command.index("-filter_complex") + 1]
    assert command.index("nokey") < command.index("-i")


async def test_stopping_a_pipeline_twice_at_once_is_safe(ffmpeg: None) -> None:
    pipeline = Pipeline(["sleep", "30"])
    await pipeline.start()

    await asyncio.gather(pipeline.stop(), pipeline.stop())
    await pipeline.stop()

    assert all(code is not None for code in pipeline.exit_codes())
    assert not pipeline.frames_dir.exists()


async def test_a_scene_frame_detected_after_its_chunk_was_taken_is_logged_and_dropped() -> None:
    pipeline = Pipeline(["true"])
    scenes = pipeline.frames_dir / "scenes.txt"
    keyframes = pipeline.frames_dir / "keyframes"
    try:
        scenes.write_text("lavfi.scd.time=3.0\nframe:9 pts:5000 pts_time:5\n")
        (keyframes / "3000.jpg").write_bytes(b"early")
        first = await pipeline.take_frames(0, 5000)
        assert [(f.time_ms, f.reason) for f in first] == [(3000, "scene_change")]

        with scenes.open("a") as f:
            f.write("lavfi.scd.time=4.0\nlavfi.scd.time=7.0\nframe:9 pts:10000 pts_time:10\n")
        (keyframes / "4000.jpg").write_bytes(b"late")
        (keyframes / "7000.jpg").write_bytes(b"on time")
        with capture_logs() as logs:
            second = await pipeline.take_frames(5000, 10_000)
    finally:
        await pipeline.stop()

    assert [(f.time_ms, f.reason) for f in second] == [(7000, "scene_change")]
    assert [e["time_ms"] for e in logs if e["event"] == "capture.scene_frame_late"] == [4000]


async def test_take_frames_waits_for_scene_detection_to_reach_the_end_of_the_chunk() -> None:
    pipeline = Pipeline(["true"])
    scenes = pipeline.frames_dir / "scenes.txt"
    (pipeline.frames_dir / "keyframes" / "7000.jpg").write_bytes(b"cut")

    async def scdet_catches_up() -> None:
        await asyncio.sleep(0.4)
        scenes.write_text(
            "frame:1 pts:7000 pts_time:7\nlavfi.scd.time=7\nframe:2 pts:10000 pts_time:10\n"
        )

    catching_up = asyncio.create_task(scdet_catches_up())
    try:
        with capture_logs() as logs:
            frames = await pipeline.take_frames(5000, 10_000)
    finally:
        await catching_up
        await pipeline.stop()

    assert [(f.time_ms, f.reason) for f in frames] == [(7000, "scene_change")]
    assert not [e for e in logs if e["event"] == "capture.scene_frame_late"]
