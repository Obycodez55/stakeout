from dataclasses import dataclass

SCHEDULED = "scheduled"
SCENE_CHANGE = "scene_change"


@dataclass(frozen=True)
class FramePick:
    time_ms: int
    reason: str


def scheduled_times_ms(duration_ms: int, interval_ms: int) -> list[int]:
    return list(range(0, duration_ms, interval_ms))


def spaced_scene_times_ms(
    scene_ms: list[int], duration_ms: int, min_gap_ms: int, *, previous_ms: int | None = None
) -> list[int]:
    kept: list[int] = []
    last = previous_ms
    for t in sorted(scene_ms):
        if t < 0 or t >= duration_ms:
            continue
        if last is None or t - last >= min_gap_ms:
            kept.append(t)
            last = t
    return kept


def pick_window(
    scheduled_ms: list[int],
    scene_ms: list[int],
    *,
    start_ms: int,
    end_ms: int,
    min_gap_ms: int,
    previous_scene_ms: int | None = None,
) -> list[FramePick]:
    scenes = spaced_scene_times_ms(
        [t for t in scene_ms if t >= start_ms], end_ms, min_gap_ms, previous_ms=previous_scene_ms
    )
    near = scenes if previous_scene_ms is None else [previous_scene_ms, *scenes]
    picks = [FramePick(t, SCENE_CHANGE) for t in scenes]
    picks += [
        FramePick(t, SCHEDULED)
        for t in scheduled_ms
        if start_ms <= t < end_ms and all(abs(t - s) >= min_gap_ms for s in near)
    ]
    return sorted(picks, key=lambda p: p.time_ms)


def select_frames(
    duration_ms: int, scene_ms: list[int], *, interval_ms: int, min_gap_ms: int
) -> list[FramePick]:
    return pick_window(
        scheduled_times_ms(duration_ms, interval_ms),
        scene_ms,
        start_ms=0,
        end_ms=duration_ms,
        min_gap_ms=min_gap_ms,
    )
