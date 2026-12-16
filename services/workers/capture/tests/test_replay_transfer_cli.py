import asyncio
import hashlib
import shutil
from pathlib import Path

import pytest

from stakeout_capture.cli import main
from stakeout_shared.replays import (
    AudioInfo,
    BuildParameters,
    Provenance,
    ReplayManifest,
    write_manifest,
)
from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client, ensure_bucket


def write_set(replays_dir: Path) -> Path:
    set_dir = replays_dir / "demo"
    (set_dir / "media" / "audio").mkdir(parents=True)
    (set_dir / "media" / "audio" / "000000.wav").write_bytes(b"audio")
    write_manifest(
        set_dir,
        ReplayManifest(
            name="demo",
            duration=5.0,
            audio=AudioInfo(chunk_count=1, total_samples=80_000),
            frames=[],
            sha256={"media/audio/000000.wav": hashlib.sha256(b"audio").hexdigest()},
            provenance=Provenance(origin="demo.mp4", end_offset=5.0, ffmpeg_version="7.1"),
            build=BuildParameters(scheduled_interval=20.0),
        ),
    )
    return set_dir


@pytest.mark.integration
def test_push_then_pull_restores_a_sets_media(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = settings.storage

    async def make_bucket() -> None:
        async with create_s3_client(storage) as client:
            await ensure_bucket(client, storage.bucket)

    asyncio.run(make_bucket())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPLAYS__ENDPOINT", storage.endpoint)
    monkeypatch.setenv("REPLAYS__ACCESS_KEY", storage.access_key)
    monkeypatch.setenv("REPLAYS__SECRET_KEY", storage.secret_key.get_secret_value())
    monkeypatch.setenv("REPLAYS__BUCKET", storage.bucket)
    set_dir = write_set(tmp_path / "replays")

    assert main(["push", "demo"]) == 0
    shutil.rmtree(set_dir / "media")
    assert main(["pull", "demo"]) == 0

    assert (set_dir / "media" / "audio" / "000000.wav").read_bytes() == b"audio"


def test_a_missing_bucket_setting_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    write_set(tmp_path / "replays")
    for name in ("ENDPOINT", "ACCESS_KEY", "SECRET_KEY"):
        monkeypatch.setenv(f"REPLAYS__{name}", "")

    assert main(["pull", "demo"]) == 1

    error = capsys.readouterr().err
    assert "REPLAYS__ENDPOINT" in error
    assert "REPLAYS__SECRET_KEY" in error


@pytest.mark.parametrize("name", ["../demo", "a/b", "", ".hidden"])
def test_a_set_name_that_isnt_a_plain_name_is_refused(
    name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["pull", name]) == 1
    assert "not a replay set name" in capsys.readouterr().err
