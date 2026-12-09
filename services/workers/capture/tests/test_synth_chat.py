from pathlib import Path

import pytest

from stakeout_capture.chat import read_chat
from stakeout_capture.cli import SYNTH_NAME, main
from stakeout_capture.synth import synth_chat
from stakeout_shared.replays import read_manifest, verify_media


def test_the_synthetic_set_carries_its_chat(ffmpeg: None, tmp_path: Path) -> None:
    assert main(["--replays-dir", str(tmp_path), "synth"]) == 0

    set_dir = tmp_path / SYNTH_NAME
    manifest = read_manifest(set_dir)
    assert manifest.chat is not None
    assert manifest.chat.platform == "synthetic"
    assert manifest.chat.message_count == len(synth_chat())
    assert read_chat(set_dir) == synth_chat()
    assert verify_media(set_dir, manifest).missing == []


@pytest.mark.usefixtures("ffmpeg")
def test_rebuilding_the_synthetic_set_is_repeatable(tmp_path: Path) -> None:
    assert main(["--replays-dir", str(tmp_path), "synth"]) == 0
    first = read_manifest(tmp_path / SYNTH_NAME).chat
    assert main(["--replays-dir", str(tmp_path), "synth"]) == 0
    assert read_manifest(tmp_path / SYNTH_NAME).chat == first
