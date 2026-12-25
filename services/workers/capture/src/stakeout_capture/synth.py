from collections.abc import Sequence
from pathlib import Path

from stakeout_capture.chat import ChatLine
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


BASELINE_EVERY = 4.0
BURST_SECONDS = 10.0
BURST_EVERY = 0.1
BASELINE_TEXTS = ("hello chat", "nice stream", "what song is this", "first time here")
BURST_TEXTS = ("LETSGOOOO KEKW", "NO WAY KEKW", "WHAT WAS THAT KEKW")


def synth_chat(patterns: Sequence[tuple[str, int]] = SYNTH_PATTERNS) -> list[ChatLine]:
    total = sum(seconds for _, seconds in patterns)
    cuts = [sum(seconds for _, seconds in patterns[: i + 1]) for i in range(len(patterns) - 1)]
    lines: list[ChatLine] = []
    for n in range(int((total - 2) // BASELINE_EVERY) + 1):
        lines.append(
            ChatLine(
                id=f"synth-base-{n}",
                stream_time=2 + n * BASELINE_EVERY,
                author_hash=f"viewer-{n % 5}",
                text=BASELINE_TEXTS[n % len(BASELINE_TEXTS)],
            )
        )
    for cut in cuts:
        for n in range(round(BURST_SECONDS / BURST_EVERY)):
            stream_time = round(cut + n * BURST_EVERY, 3)
            if stream_time >= total:
                break
            lines.append(
                ChatLine(
                    id=f"synth-burst-{cut}-{n}",
                    stream_time=stream_time,
                    author_hash=f"viewer-{n % 12}",
                    text=BURST_TEXTS[n % len(BURST_TEXTS)],
                    emotes=["KEKW"],
                )
            )
    return sorted(lines, key=lambda line: (line.stream_time, line.id))
