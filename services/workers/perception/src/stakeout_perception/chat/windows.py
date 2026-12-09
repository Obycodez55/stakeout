import math
from collections import defaultdict
from dataclasses import dataclass

from stakeout_perception.chat.stats import WindowMessage, WindowStats, window_stats

WINDOW_SECONDS = 10
GRACE_SECONDS = 15


@dataclass(frozen=True)
class ClosedWindow:
    window_start: int
    window_end: int
    chat_available: bool
    stats: WindowStats


@dataclass
class _Outage:
    start: float
    end: float | None


class WindowAccumulator:
    def __init__(self, start_at: float, last_closed_end: int | None = None) -> None:
        self.first_full = math.ceil(start_at / WINDOW_SECONDS) * WINDOW_SECONDS
        self.next_start = (
            last_closed_end
            if last_closed_end is not None
            else math.floor(start_at / WINDOW_SECONDS) * WINDOW_SECONDS
        )
        self.buckets: defaultdict[int, list[WindowMessage]] = defaultdict(list)
        self.outages: list[_Outage] = []
        if self.next_start < self.first_full:
            self.outages.append(_Outage(self.next_start, self.first_full))
        self.late = 0

    def add(self, message: WindowMessage) -> None:
        start = math.floor(message.stream_time / WINDOW_SECONDS) * WINDOW_SECONDS
        if start < self.first_full:
            return
        if start < self.next_start:
            self.late += 1
            return
        self.buckets[start].append(message)

    def take_late(self) -> int:
        late, self.late = self.late, 0
        return late

    def set_available(self, available: bool, at: float) -> None:
        open_outage = self.outages[-1] if self.outages and self.outages[-1].end is None else None
        if not available and open_outage is None:
            self.outages.append(_Outage(at, None))
        elif available and open_outage is not None:
            open_outage.end = at

    def close_ready(self, now: float) -> list[ClosedWindow]:
        closed = []
        while self.next_start + WINDOW_SECONDS + GRACE_SECONDS <= now:
            start = self.next_start
            end = start + WINDOW_SECONDS
            closed.append(
                ClosedWindow(
                    start,
                    end,
                    not self._unavailable(start, end),
                    window_stats(self.buckets.pop(start, [])),
                )
            )
            self.next_start = end
        return closed

    def _unavailable(self, start: int, end: int) -> bool:
        return any(o.start < end and (o.end is None or o.end > start) for o in self.outages)
