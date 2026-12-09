import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

from stakeout_shared.replays import CHAT_FILE, ChatInfo, sha256_file

WINDOW_SECONDS = 10


class ChatLine(BaseModel):
    id: str
    stream_time: float
    sent_at: str | None = None
    author_hash: str
    text: str
    emotes: list[str] = []


@dataclass(frozen=True)
class ReplayWindow:
    window_start: int
    window_end: int
    chat_available: bool
    messages: list[ChatLine]


def parse_raw_lines(text: str) -> list[ChatLine]:
    return [ChatLine.model_validate_json(raw) for raw in text.splitlines() if raw.strip()]


def shift_chat(lines: Iterable[ChatLine], start: float, duration: float) -> list[ChatLine]:
    shifted = [
        line.model_copy(update={"stream_time": round(line.stream_time - start, 3)})
        for line in lines
        if start <= line.stream_time < start + duration
    ]
    return sorted(shifted, key=lambda line: (line.stream_time, line.id))


def write_chat(set_dir: Path, platform: str, lines: Sequence[ChatLine]) -> ChatInfo:
    path = set_dir / CHAT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(line.model_dump(exclude_none=True)) + "\n" for line in lines),
        encoding="utf-8",
    )
    return ChatInfo(platform=platform, message_count=len(lines), sha256=sha256_file(path))


def read_chat(set_dir: Path) -> list[ChatLine] | None:
    path = set_dir / CHAT_FILE
    if not path.is_file():
        return None
    return parse_raw_lines(path.read_text(encoding="utf-8"))


class ReplayWindows:
    def __init__(self, lines: Sequence[ChatLine] | None, duration: float) -> None:
        self.available = lines is not None
        self.buckets: dict[int, list[ChatLine]] = {}
        for line in sorted(lines or [], key=lambda line: (line.stream_time, line.id)):
            start = math.floor(line.stream_time / WINDOW_SECONDS) * WINDOW_SECONDS
            self.buckets.setdefault(start, []).append(line)
        self.full_windows = math.floor(duration / WINDOW_SECONDS)
        self.next_start = 0

    def ready(self, position: float) -> list[ReplayWindow]:
        windows = []
        while (
            self.next_start // WINDOW_SECONDS < self.full_windows
            and self.next_start + WINDOW_SECONDS <= position
        ):
            start = self.next_start
            windows.append(
                ReplayWindow(
                    start, start + WINDOW_SECONDS, self.available, self.buckets.pop(start, [])
                )
            )
            self.next_start += WINDOW_SECONDS
        return windows
