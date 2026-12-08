import json
from pathlib import Path

import pytest

from stakeout_shared.replays import (
    FORMAT_VERSION,
    AudioInfo,
    ReplayManifest,
    UnsupportedFormatVersionError,
    read_manifest,
    write_manifest,
)

MANIFEST = {
    "format_version": FORMAT_VERSION,
    "name": "demo",
    "duration": 12.5,
    "audio": {"chunk_count": 3, "total_samples": 200_000},
    "frames": [{"stream_time": 0.0, "reason": "scheduled", "file": "media/frames/0.jpg"}],
    "sha256": {},
    "provenance": {"origin": "demo.mp4", "end_offset": 12.5, "ffmpeg_version": "7.1"},
    "build": {"scene_threshold": 0.3, "min_frame_gap": 2.0, "scheduled_interval": 20.0},
}


def write_raw(set_dir: Path, raw: dict[str, object]) -> None:
    set_dir.mkdir(parents=True, exist_ok=True)
    (set_dir / "manifest.json").write_text(json.dumps(raw))


def test_round_trip(tmp_path: Path) -> None:
    manifest = ReplayManifest.model_validate(MANIFEST)
    write_manifest(tmp_path / "demo", manifest)
    assert read_manifest(tmp_path / "demo") == manifest
    assert manifest.provenance.yt_dlp_version is None


def test_unknown_fields_are_ignored(tmp_path: Path) -> None:
    raw = {**MANIFEST, "chat_log": "chat.jsonl", "audio": {**MANIFEST["audio"], "extra": 1}}  # type: ignore[dict-item]
    write_raw(tmp_path, raw)
    assert read_manifest(tmp_path).name == "demo"


def test_newer_format_version_is_refused_with_clear_message(tmp_path: Path) -> None:
    write_raw(tmp_path, {"format_version": FORMAT_VERSION + 1, "something": "new"})
    with pytest.raises(UnsupportedFormatVersionError, match=r"format_version 2.*up to 1"):
        read_manifest(tmp_path)


def test_chunk_math_durations_sum_and_stream_time_is_contiguous() -> None:
    audio = AudioInfo(chunk_count=3, total_samples=2 * 80_000 + 12_345)
    durations = [audio.chunk_duration(i) for i in range(audio.chunk_count)]
    assert durations == [5.0, 5.0, 12_345 / 16_000]
    assert sum(durations) == pytest.approx(audio.total_samples / 16_000)
    for i in range(audio.chunk_count - 1):
        assert audio.chunk_stream_time(i) + durations[i] == audio.chunk_stream_time(i + 1)
