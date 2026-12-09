import itertools
import json
import subprocess
import wave
from pathlib import Path

import pytest

from stakeout_capture.build import build_replay_set
from stakeout_capture.synth import generate_source
from stakeout_shared.replays import MediaCheck, read_manifest, sha256_file, verify_media

PATTERNS = (("smptebars", 8), ("testsrc", 9), ("smptehdbars", 8))


@pytest.fixture(scope="module")
def built(ffmpeg: None, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("build")
    src = root / "src.mp4"
    generate_source(src, PATTERNS, size="1600x900", fps=10)
    return build_replay_set(src, "tiny", root / "replays", origin="synthetic:test")


def test_rebuild_requires_force(ffmpeg: None, tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    generate_source(src, (("smptebars", 3), ("testsrc", 3)), size="320x180")
    build_replay_set(src, "again", tmp_path / "replays")
    with pytest.raises(RuntimeError, match="--force"):
        build_replay_set(src, "again", tmp_path / "replays")
    assert build_replay_set(src, "again", tmp_path / "replays", force=True).is_dir()


def test_chunks_are_exact_and_contiguous(built: Path) -> None:
    manifest = read_manifest(built)
    audio = manifest.audio
    assert audio.codec == "pcm_s16le"
    assert audio.sample_rate == 16000
    assert audio.chunk_count == -(-audio.total_samples // 80_000)
    samples: list[int] = []
    for seq in range(audio.chunk_count):
        with wave.open(str(built / f"media/audio/{seq:06d}.wav")) as w:
            assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000)
            samples.append(w.getnframes())
    assert all(n == 80_000 for n in samples[:-1])
    assert 0 < samples[-1] <= 80_000
    assert sum(samples) == audio.total_samples
    assert manifest.duration == audio.total_samples / 16000
    stream_times = [audio.chunk_stream_time(seq) for seq in range(audio.chunk_count)]
    assert stream_times == [seq * 5.0 for seq in range(audio.chunk_count)]
    for seq in range(audio.chunk_count - 1):
        assert stream_times[seq] + samples[seq] / 16000 == stream_times[seq + 1]


def test_frames_have_both_reasons_and_respect_the_gap(built: Path) -> None:
    manifest = read_manifest(built)
    reasons = {f.reason for f in manifest.frames}
    assert reasons == {"scheduled", "scene_change"}
    gap = manifest.build.min_frame_gap
    assert gap is not None
    scenes = [f.stream_time for f in manifest.frames if f.reason == "scene_change"]
    assert len(scenes) >= 2
    assert all(b - a >= gap for a, b in itertools.pairwise(scenes))
    for f in manifest.frames:
        if f.reason == "scheduled":
            assert all(abs(f.stream_time - s) >= gap for s in scenes)
        assert f.file == f"media/frames/{round(f.stream_time * 1000)}.jpg"
    times = [f.stream_time for f in manifest.frames]
    assert times == sorted(times)


def test_frames_are_scaled_to_the_longest_side(built: Path) -> None:
    frame = built / read_manifest(built).frames[0].file
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-of",
            "json",
            "-show_entries",
            "stream=width,height",
            str(frame),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    assert max(stream["width"], stream["height"]) == 1280


def test_every_file_matches_its_manifest_hash(built: Path) -> None:
    manifest = read_manifest(built)
    expected = {f"media/audio/{s:06d}.wav" for s in range(manifest.audio.chunk_count)}
    expected |= {f.file for f in manifest.frames}
    assert set(manifest.sha256) == expected
    for rel, digest in manifest.sha256.items():
        assert sha256_file(built / rel) == digest
    assert verify_media(built, manifest) == MediaCheck(missing=[], changed=[])


def test_provenance_and_parameters_recorded(built: Path) -> None:
    manifest = read_manifest(built)
    assert manifest.format_version == 1
    assert manifest.provenance.origin == "synthetic:test"
    assert manifest.provenance.ffmpeg_version
    assert manifest.provenance.yt_dlp_version is None
    assert manifest.build.scene_threshold == 0.3
    assert manifest.build.scheduled_interval == 20.0


def test_a_frame_time_past_the_last_video_frame_is_skipped(ffmpeg: None, tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    subprocess.run(
        [
            *("ffmpeg", "-y", "-v", "error"),
            *("-f", "lavfi", "-i", "testsrc=size=320x180:rate=10:duration=20,format=yuv420p"),
            *("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=21"),
            *("-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(src)),
        ],
        check=True,
    )
    set_dir = build_replay_set(src, "long-audio", tmp_path / "replays")
    manifest = read_manifest(set_dir)
    assert manifest.frames
    assert all(frame.stream_time < 20 for frame in manifest.frames)
    assert verify_media(set_dir, manifest) == MediaCheck(missing=[], changed=[])
