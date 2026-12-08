from dataclasses import dataclass

SCHEDULED = "scheduled"
SCENE_CHANGE = "scene_change"


@dataclass(frozen=True)
class FramePick:
    time_ms: int
    reason: str


def scheduled_times_ms(duration_ms: int, interval_ms: int) -> list[int]:
    return list(range(0, duration_ms, interval_ms))


def spaced_scene_times_ms(scene_ms: list[int], duration_ms: int, min_gap_ms: int) -> list[int]:
    kept: list[int] = []
    for t in sorted(scene_ms):
        if t < 0 or t >= duration_ms:
            continue
        if not kept or t - kept[-1] >= min_gap_ms:
            kept.append(t)
    return kept


def select_frames(
    duration_ms: int, scene_ms: list[int], *, interval_ms: int, min_gap_ms: int
) -> list[FramePick]:
    scenes = spaced_scene_times_ms(scene_ms, duration_ms, min_gap_ms)
    picks = [FramePick(t, SCENE_CHANGE) for t in scenes]
    picks += [
        FramePick(t, SCHEDULED)
        for t in scheduled_times_ms(duration_ms, interval_ms)
        if all(abs(t - s) >= min_gap_ms for s in scenes)
    ]
    return sorted(picks, key=lambda p: p.time_ms)
