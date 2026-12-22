import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from statistics import fmean, median

from stakeout_evals.labels import (
    HypePeakLabel,
    Labels,
    MomentLabel,
    Occurrence,
    Recap,
    TriggerLabel,
)

PEAK_MIN_SCORE = 70
PEAK_MIN_GAP_S = 60.0
FALSE_CLASSES = ("duplicate", "recap", "other")


@dataclass(frozen=True)
class MomentView:
    id: str
    start: float
    title: str
    detail: str
    quotes: tuple[str, ...] = ()


@dataclass(frozen=True)
class HypePoint:
    window_start: float
    window_end: float
    score: int


@dataclass(frozen=True)
class Peak:
    at: float
    score: int


@dataclass(frozen=True)
class TimingError:
    count: int
    median_s: float | None
    p90_s: float | None
    bias_s: float | None = None


@dataclass(frozen=True)
class Hit:
    label_id: str
    moment_id: str
    title: str
    at: float
    start: float
    error_s: float


@dataclass(frozen=True)
class Duplicate:
    label_id: str
    moment_ids: list[str]


@dataclass(frozen=True)
class Unmatched:
    id: str
    start: float
    title: str


@dataclass(frozen=True)
class MomentScore:
    label_count: int
    moment_count: int
    exhaustive: bool
    hits: list[Hit]
    misses: list[str]
    recall: float | None
    precision: float | None
    timing_error: TimingError
    duplicates: list[Duplicate]
    unmatched: list[Unmatched]


@dataclass(frozen=True)
class PeakHit:
    label_at: float
    peak_at: float
    error_s: float


@dataclass(frozen=True)
class HypeScore:
    peaks: list[Peak]
    recall: float | None
    precision: float | None
    timing_error: TimingError
    hits: list[PeakHit] = field(default_factory=list)
    missed: list[float] = field(default_factory=list)
    unmatched_peaks: list[float] = field(default_factory=list)
    peaks_in_quiet: list[Peak] = field(default_factory=list)


@dataclass(frozen=True)
class AlertHit:
    at: float
    alert_at: float
    error_s: float


@dataclass(frozen=True)
class FalseAlert:
    at: float
    kind: str


@dataclass(frozen=True)
class TriggerResult:
    id: str
    occurrences: int
    alerts: int
    matched: int
    hits: list[AlertHit]
    missed: list[float]
    false: list[FalseAlert]
    precision: float | None
    recall: float | None


@dataclass(frozen=True)
class TriggerScore:
    triggers: list[TriggerResult]
    precision: float | None
    recall: float | None
    macro_precision: float | None
    macro_recall: float | None
    timing_error: TimingError
    false_alerts_per_hour: float
    false_by_class: dict[str, int]


def percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = (len(ordered) - 1) * q / 100
    low, high = math.floor(rank), math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def timing_error(errors: Sequence[float]) -> TimingError:
    absolute = [abs(e) for e in errors]
    return TimingError(
        count=len(absolute),
        median_s=median(absolute) if absolute else None,
        p90_s=percentile(absolute, 90),
        bias_s=median(errors) if errors else None,
    )


def _matches(label: MomentLabel, moment: MomentView) -> bool:
    if abs(moment.start - label.at) > label.tolerance_s:
        return False
    if not label.keywords:
        return True
    haystack = " ".join([moment.title, moment.detail, *moment.quotes]).lower()
    return any(keyword.lower() in haystack for keyword in label.keywords)


def score_moments(labels: Labels, moments: Sequence[MomentView]) -> MomentScore:
    hits: list[Hit] = []
    misses: list[str] = []
    duplicates: list[Duplicate] = []
    matched: set[str] = set()
    for label in labels.moments:
        candidates = sorted(
            (m for m in moments if _matches(label, m)),
            key=lambda m: (abs(m.start - label.at), m.start),
        )
        if not candidates:
            misses.append(label.id)
            continue
        best = candidates[0]
        hits.append(Hit(label.id, best.id, best.title, label.at, best.start, best.start - label.at))
        matched.update(m.id for m in candidates)
        if len(candidates) > 1:
            duplicates.append(Duplicate(label.id, [m.id for m in candidates]))
    unmatched = [Unmatched(m.id, m.start, m.title) for m in moments if m.id not in matched]
    return MomentScore(
        label_count=len(labels.moments),
        moment_count=len(moments),
        exhaustive=labels.exhaustive,
        hits=hits,
        misses=misses,
        recall=len(hits) / len(labels.moments) if labels.moments else None,
        precision=(len(matched) / len(moments) if moments else None) if labels.exhaustive else None,
        timing_error=timing_error([h.error_s for h in hits]),
        duplicates=duplicates,
        unmatched=sorted(unmatched, key=lambda u: u.start),
    )


def find_peaks(points: Sequence[HypePoint]) -> list[Peak]:
    ordered = sorted(points, key=lambda p: p.window_start)
    candidates = [
        Peak(p.window_start, p.score)
        for i, p in enumerate(ordered)
        if p.score >= PEAK_MIN_SCORE
        and (i == 0 or p.score > ordered[i - 1].score)
        and (i == len(ordered) - 1 or p.score >= ordered[i + 1].score)
    ]
    kept: list[Peak] = []
    for peak in sorted(candidates, key=lambda p: (-p.score, p.at)):
        if all(abs(peak.at - other.at) >= PEAK_MIN_GAP_S for other in kept):
            kept.append(peak)
    return sorted(kept, key=lambda p: p.at)


def _nearest(label: HypePeakLabel, peaks: Sequence[Peak]) -> Peak | None:
    near = [p for p in peaks if abs(p.at - label.at) <= label.tolerance_s]
    return min(near, key=lambda p: abs(p.at - label.at), default=None)


def score_hype(labels: Labels, points: Sequence[HypePoint]) -> HypeScore:
    peaks = find_peaks(points)
    hits: list[PeakHit] = []
    missed: list[float] = []
    for label in labels.hype_peaks:
        peak = _nearest(label, peaks)
        if peak is None:
            missed.append(label.at)
        else:
            hits.append(PeakHit(label.at, peak.at, peak.at - label.at))
    matched_peaks = {
        p.at
        for p in peaks
        if any(abs(p.at - label.at) <= label.tolerance_s for label in labels.hype_peaks)
    }
    return HypeScore(
        peaks=peaks,
        recall=len(hits) / len(labels.hype_peaks) if labels.hype_peaks else None,
        precision=len(matched_peaks) / len(peaks) if peaks and labels.hype_peaks else None,
        timing_error=timing_error([h.error_s for h in hits]),
        hits=hits,
        missed=missed,
        unmatched_peaks=[p.at for p in peaks if p.at not in matched_peaks]
        if labels.hype_peaks
        else [],
        peaks_in_quiet=[p for p in peaks if any(q.start <= p.at <= q.end for q in labels.quiet)],
    )


def near_share(labels: Labels, alerts: Sequence[float], within_s: float) -> float | None:
    marks = [m.at for m in labels.moments] + [p.at for p in labels.hype_peaks]
    if not alerts or not marks:
        return None
    return sum(any(abs(t - at) <= within_s for at in marks) for t in alerts) / len(alerts)


def _pair(occurrences: Sequence[Occurrence], alerts: Sequence[float]) -> dict[int, int]:
    """Alert index to occurrence index: as many pairs as possible, earlier alerts first, each as
    close to its occurrence as that allows."""
    costs = [
        {a: abs(t - o.at) for a, t in enumerate(alerts) if _in_window(o, t)} for o in occurrences
    ]
    owner: dict[int, int] = {}
    while True:
        paths: dict[int, tuple[float, list[tuple[int, int]]]] = {}
        paired = set(owner.values())
        steps: list[tuple[float, list[tuple[int, int]], int]] = [
            (0.0, [], i) for i in range(len(occurrences)) if i not in paired
        ]
        while steps:
            total, path, i = steps.pop(0)
            for a, cost in costs[i].items():
                if owner.get(a) == i or (a in paths and paths[a][0] <= total + cost):
                    continue
                paths[a] = (total + cost, [*path, (a, i)])
                if a in owner:
                    taken = total + cost - costs[owner[a]][a]
                    steps.append((taken, paths[a][1], owner[a]))
        free = [a for a in paths if a not in owner]
        if not free:
            return owner
        owner.update(paths[min(free)][1])


def _match_alerts(
    occurrences: Sequence[Occurrence], alerts: Sequence[float]
) -> tuple[list[AlertHit], list[float], list[Occurrence], list[float]]:
    raised = sorted(alerts)
    owner = _pair(occurrences, raised)
    matched = [occurrences[i] for i in owner.values()]
    hits = [
        AlertHit(occurrences[i].at, raised[a], raised[a] - occurrences[i].at)
        for a, i in owner.items()
    ]
    paired = set(owner.values())
    missed = [o.at for i, o in enumerate(occurrences) if i not in paired]
    left = [t for a, t in enumerate(raised) if a not in owner]
    return sorted(hits, key=lambda h: h.at), sorted(missed), matched, left


def _in_window(occurrence: Occurrence, t: float) -> bool:
    return occurrence.at - occurrence.early_s <= t <= occurrence.at + occurrence.late_s


def _classify(t: float, matched: Sequence[Occurrence], recaps: Sequence[Recap]) -> FalseAlert:
    if any(_in_window(o, t) for o in matched):
        return FalseAlert(t, "duplicate")
    if any(r.covers(t) for r in recaps):
        return FalseAlert(t, "recap")
    return FalseAlert(t, "other")


def _mean(values: Sequence[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return fmean(known) if known else None


def score_triggers(
    labels: Sequence[TriggerLabel], alerts: Mapping[str, Sequence[float]], *, duration_s: float
) -> TriggerScore:
    results = []
    for label in labels:
        raised = alerts.get(label.id, [])
        hits, missed, found, unmatched = _match_alerts(label.occurrences, raised)
        results.append(
            TriggerResult(
                id=label.id,
                occurrences=len(label.occurrences),
                alerts=len(raised),
                matched=len(hits),
                hits=hits,
                missed=missed,
                false=[_classify(t, found, label.recaps) for t in unmatched],
                precision=len(hits) / len(raised) if raised else None,
                recall=len(hits) / len(label.occurrences) if label.occurrences else None,
            )
        )
    matched = sum(r.matched for r in results)
    raised_total = sum(r.alerts for r in results)
    expected = sum(r.occurrences for r in results)
    return TriggerScore(
        triggers=results,
        precision=matched / raised_total if raised_total else None,
        recall=matched / expected if expected else None,
        macro_precision=_mean([r.precision for r in results]),
        macro_recall=_mean([r.recall for r in results]),
        timing_error=timing_error([h.error_s for r in results for h in r.hits]),
        false_alerts_per_hour=(raised_total - matched) / (duration_s / 3600) if duration_s else 0.0,
        false_by_class={
            kind: sum(f.kind == kind for r in results for f in r.false) for kind in FALSE_CLASSES
        },
    )
