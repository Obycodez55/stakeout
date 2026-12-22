import asyncio
import io
import subprocess
import uuid
import wave
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from stakeout_capture.live import (
    LiveStream,
    backoff_delay,
    capture_lag,
    make_pipeline,
    media_url_for,
    recent_deaths,
    stall_reason,
)
from stakeout_capture.pipeline import (
    CHUNK_BYTES,
    KEYFRAMES_DIR,
    SAMPLE_RATE,
    Pipeline,
    ffmpeg_command,
    find_tool,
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


@pytest.mark.parametrize("platform", ["youtube", "twitch", "hls"])
def test_segments_are_fetched_in_parallel(platform: str) -> None:
    command = source_command(platform, "https://example.com/live")
    assert int(command[command.index("--stream-segment-threads") + 1]) > 1


def test_an_unknown_platform_has_no_pipeline() -> None:
    with pytest.raises(ValueError, match="kick"):
        source_command("kick", "https://kick.com/x")


def test_ffmpeg_writes_pcm_to_stdout_and_frames_to_the_directory(tmp_path: Path) -> None:
    command = ffmpeg_command(tmp_path, "twitch")
    assert command[command.index("-f") + 1 : command.index("-f") + 3] == ["s16le", "pipe:1"]
    assert str(tmp_path / "%d.jpg") in command
    assert "select=" in command[command.index("-filter_complex") + 1]
    assert command.index("nokey") < command.index("-i")


async def test_stopping_a_pipeline_twice_at_once_is_safe(ffmpeg: None) -> None:
    pipeline = Pipeline(["sleep", "30"], "twitch")
    await pipeline.start()

    await asyncio.gather(pipeline.stop(), pipeline.stop())
    await pipeline.stop()

    assert all(code is not None for code in pipeline.exit_codes())
    assert not pipeline.frames_dir.exists()


async def test_a_scene_frame_detected_after_its_chunk_was_taken_is_logged_and_dropped() -> None:
    pipeline = Pipeline(["true"], "twitch")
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
    pipeline = Pipeline(["true"], "twitch")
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


@pytest.mark.parametrize("platform", ["youtube", "hls"])
def test_only_twitch_retimes_its_source(tmp_path: Path, platform: str) -> None:
    encode = (
        "scale=w='if(gt(iw,ih),min(1280,iw),-2)':h='if(gt(iw,ih),-2,min(1280,ih))',"
        "format=yuvj420p,settb=1/1000"
    )
    graph = (
        "[0:v:0]split=3[scheduled][detect][keyframes];"
        "[scheduled]select='isnan(prev_selected_t)+gt(floor(t/20),floor(prev_selected_t/20))',"
        f"{encode}[s];"
        "[detect]scale=320:-2,scdet=threshold=30,"
        f"metadata=mode=print:file={tmp_path / 'scenes.txt'}:direct=1[d];"
        f"[keyframes]{encode}[k]"
    )

    def images(label: str, directory: Path) -> list[str]:
        return [
            *("-map", label, "-fps_mode", "vfr", "-enc_time_base:v", "1/1000"),
            *("-threads:v", "1", "-q:v", "5", "-f", "image2", "-atomic_writing", "1"),
            *("-frame_pts", "1", str(directory / "%d.jpg")),
        ]

    assert ffmpeg_command(tmp_path, platform) == [
        find_tool("ffmpeg"),
        *("-hide_banner", "-loglevel", "error", "-skip_frame:v", "nokey", "-i", "pipe:0"),
        *("-filter_complex", graph),
        *("-map", "0:a:0", "-ac", "1", "-ar", "16000"),
        *("-f", "s16le", "pipe:1"),
        *images("[s]", tmp_path),
        *("-map", "[d]", "-f", "null", "-"),
        *images("[k]", tmp_path / KEYFRAMES_DIR),
    ]


async def test_the_capture_pipeline_knows_which_platform_it_is_reading() -> None:
    url = "https://www.twitch.tv/abc"
    pipeline = make_pipeline(LiveStream(uuid.uuid4(), "twitch:abc/1", "twitch", url, url, None))
    assert isinstance(pipeline, Pipeline)
    assert pipeline.platform == "twitch"
    await pipeline.stop()


@pytest.fixture(scope="module")
def hls_segments(ffmpeg: None, tmp_path_factory: pytest.TempPathFactory) -> list[bytes]:
    """120 s of fMP4 HLS in 2 s segments, the init segment first."""
    out = tmp_path_factory.mktemp("hls")
    subprocess.run(
        [
            "ffmpeg",
            *("-hide_banner", "-loglevel", "error"),
            *("-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=120,format=yuv420p"),
            *("-f", "lavfi", "-i", "sine=frequency=440:duration=120"),
            *("-c:v", "libx264", "-preset", "ultrafast", "-g", "20", "-c:a", "aac"),
            *("-f", "hls", "-hls_time", "2", "-hls_list_size", "0"),
            *("-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4"),
            *("-hls_segment_filename", "%d.m4s", "out.m3u8"),
        ],
        cwd=out,
        check=True,
    )
    return [(out / name).read_bytes() for name in ("init.mp4", *(f"{n}.m4s" for n in range(60)))]


@pytest.mark.parametrize(
    ("sent", "seconds"),
    [
        pytest.param([*range(5), *range(8, 10)], 20.0, id="short-gap-is-kept"),
        # ffmpeg itself drops the first 2 s after a step back
        pytest.param([*range(10), *range(2, 10)], 34.0, id="step-back-adds-no-silence"),
        pytest.param([*range(5), *range(55, 60)], 20.0, id="long-jump-is-closed-up"),
    ],
)
def test_twitch_audio_and_frames_stay_on_one_timeline_when_the_source_clock_jumps(
    hls_segments: list[bytes], tmp_path: Path, sent: list[int], seconds: float
) -> None:
    (tmp_path / KEYFRAMES_DIR).mkdir()

    result = subprocess.run(
        ffmpeg_command(tmp_path, "twitch"),
        input=b"".join([hls_segments[0], *(hls_segments[n + 1] for n in sent)]),
        capture_output=True,
        check=True,
    )

    assert len(result.stdout) / 2 / SAMPLE_RATE == pytest.approx(seconds, abs=0.2)
    last_keyframe = max(int(p.stem) for p in (tmp_path / KEYFRAMES_DIR).glob("*.jpg"))
    assert last_keyframe / 1000 == pytest.approx(seconds - 2, abs=0.2)
