from collections.abc import Sequence
from pathlib import Path

from stakeout_capture.ffmpeg import run

SYNTH_PATTERNS: tuple[tuple[str, int], ...] = (
    ("smptebars", 19),
    ("testsrc", 26),
    ("smptehdbars", 15),
)


def generate_source(
    dest: Path,
    patterns: Sequence[tuple[str, int]] = SYNTH_PATTERNS,
    *,
    size: str = "640x360",
    fps: int = 10,
) -> None:
    """Write a video with a sine tone, hard-cutting between lavfi test patterns."""
    total = sum(seconds for _, seconds in patterns)
    args = ["ffmpeg", "-y", "-v", "error"]
    for name, seconds in patterns:
        graph = f"{name}=size={size}:rate={fps}:duration={seconds},format=yuv420p,setsar=1"
        args += ["-f", "lavfi", "-i", graph]
    args += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=16000:duration={total}"]
    inputs = "".join(f"[{i}:v]" for i in range(len(patterns)))
    args += [
        "-filter_complex",
        f"{inputs}concat=n={len(patterns)}:v=1:a=0[v]",
        "-map",
        "[v]",
        "-map",
        f"{len(patterns)}:a",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        str(dest),
    ]
    run(args)
