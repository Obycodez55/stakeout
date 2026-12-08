import os

import pytest

from stakeout_capture.ffmpeg import FfmpegMissingError, require_ffmpeg


@pytest.fixture(scope="session")
def ffmpeg() -> None:
    try:
        require_ffmpeg()
    except FfmpegMissingError as exc:
        if os.environ.get("CI"):
            pytest.fail(str(exc), pytrace=False)
        pytest.skip(str(exc))
