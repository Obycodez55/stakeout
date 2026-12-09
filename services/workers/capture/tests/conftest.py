import os

import pytest

from stakeout_capture.ffmpeg import FfmpegMissingError, require_ffmpeg
from stakeout_capture.pipeline import ToolMissingError, find_tool


@pytest.fixture(scope="session")
def ffmpeg() -> None:
    try:
        require_ffmpeg()
    except FfmpegMissingError as exc:
        if os.environ.get("CI"):
            pytest.fail(str(exc), pytrace=False)
        pytest.skip(str(exc))


@pytest.fixture(scope="session")
def streamlink(ffmpeg: None) -> None:
    try:
        find_tool("streamlink")
    except ToolMissingError as exc:
        message = f"{exc}: run `uv sync` to install it"
        if os.environ.get("CI"):
            pytest.fail(message, pytrace=False)
        pytest.skip(message)
