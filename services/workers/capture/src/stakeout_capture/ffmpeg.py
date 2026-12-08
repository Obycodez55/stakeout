import os
import shutil
import subprocess
from collections.abc import Sequence


class FfmpegMissingError(RuntimeError):
    pass


def require_ffmpeg() -> None:
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return
    if os.environ.get("CI"):
        raise FfmpegMissingError("ffmpeg/ffprobe not found on PATH: install ffmpeg in the CI job")
    raise FfmpegMissingError("ffmpeg/ffprobe not found. Install it with: brew install ffmpeg")


def run(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-15:])
        raise RuntimeError(f"{args[0]} failed (exit {result.returncode}):\n{tail}")
    return result


def ffmpeg_version() -> str:
    first_line = run(["ffmpeg", "-version"]).stdout.splitlines()[0]
    return first_line.split()[2]
