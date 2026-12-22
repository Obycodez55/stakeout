import json
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from stakeout_evals.labels import Labels
from stakeout_evals.scoring import (
    HypePoint,
    MomentView,
    near_share,
    percentile,
    score_hype,
    score_moments,
    score_triggers,
)
from stakeout_shared.settings import TriggersSettings

REPORT_VERSION = 1
MIN_PRECISION = 0.80
MIN_RECALL = 0.70
MAX_MOMENT_TO_ALERT_P90_S = 20.0
SPEED_WITHIN_S = (20, 30)
CASCADE_ROLES = ("verifier", "confirmer")
UNPROMPTED_KINDS = ("automatic", "hype")
NEAR_S = 60.0
MIN_NEAR_SHARE = 0.5


class MomentRecord(BaseModel):
    id: str
    start: float
    end: float
    kind: str
    title: str
    detail: str
    quotes: list[str] = Field(default_factory=list)


class HypeRecord(BaseModel):
    window_start: float
    window_end: float
    score: int


class HypeCollected(BaseModel):
    available: bool
    reason: str | None = None
    points: list[HypeRecord] = Field(default_factory=list)


class ModelUsage(BaseModel):
    role: str
    provider: str
    model: str
    calls: int
    errors: int
    cost_usd: str
    unpriced_calls: int
    input_tokens: int
    output_tokens: int


class TriggerRecord(BaseModel):
    label_id: str
    trigger_id: str | None = None
    text: str
    compiled: dict[str, Any] | None = None
    compiler_version: str | None = None
    error: str | None = None


class AlertRecord(BaseModel):
    id: str
    kind: str
    trigger_id: str | None = None
    stream_time: float
    created_at: datetime
    source_created_at: datetime
    title: str
    quote: str | None = None
    decision: dict[str, Any] = Field(default_factory=dict)


class EvaluationCounts(BaseModel):
    verified: int = 0
    escalated: int = 0


class FeedbackCount(BaseModel):
    kind: str
    up: int
    down: int


class Collected(BaseModel):
    set_name: str
    run_id: str
    stream_id: str
    duration_s: float
    status: Literal["complete", "failed"]
    failure: str | None = None
    profile: str
    pace: str | None = None
    moments: list[MomentRecord] = Field(default_factory=list)
    hype: HypeCollected = Field(default_factory=lambda: HypeCollected(available=False))
    model_calls: list[ModelUsage] = Field(default_factory=list)
    latency_s: list[float] = Field(default_factory=list)
    playback_started_at: datetime | None = None
    triggers: list[TriggerRecord] = Field(default_factory=list)
    alerts: list[AlertRecord] = Field(default_factory=list)
    evaluations: EvaluationCounts = Field(default_factory=EvaluationCounts)
    feedback: list[FeedbackCount] = Field(default_factory=list)


def _cost(collected: Collected) -> dict[str, Any]:
    by_role: dict[str, dict[str, Any]] = {}
    total = Decimal(0)
    for usage in collected.model_calls:
        role = by_role.setdefault(
            usage.role, {"calls": 0, "errors": 0, "cost_usd": Decimal(0), "unpriced_calls": 0}
        )
        role["calls"] += usage.calls
        role["errors"] += usage.errors
        role["unpriced_calls"] += usage.unpriced_calls
        role["cost_usd"] += Decimal(usage.cost_usd)
        total += Decimal(usage.cost_usd)
    return {
        "total_usd": str(total),
        "calls": sum(u.calls for u in collected.model_calls),
        "by_role": {
            name: {**role, "cost_usd": str(role["cost_usd"])} for name, role in by_role.items()
        },
        "models": [
            {"role": u.role, "provider": u.provider, "model": u.model, "calls": u.calls}
            for u in collected.model_calls
        ],
    }


def _hype(collected: Collected, labels: Labels) -> dict[str, Any]:
    if not collected.hype.available:
        return {"available": False, "reason": collected.hype.reason}
    points = [HypePoint(p.window_start, p.window_end, p.score) for p in collected.hype.points]
    return {"available": True, "point_count": len(points), **asdict(score_hype(labels, points))}


def _spread(values: list[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "median_s": percentile(values, 50),
        "p90_s": percentile(values, 90),
    }


def _failures(precision: float | None, recall: float | None, speed_p90: float | None) -> list[str]:
    failures = []
    if precision is not None and precision < MIN_PRECISION:
        failures.append(f"trigger precision {precision:.0%} is below {MIN_PRECISION:.0%}")
    if recall is not None and recall < MIN_RECALL:
        failures.append(f"trigger recall {recall:.0%} is below {MIN_RECALL:.0%}")
    if speed_p90 is not None and speed_p90 > MAX_MOMENT_TO_ALERT_P90_S:
        failures.append(
            f"moment to alert p90 {speed_p90:.1f} s is over {MAX_MOMENT_TO_ALERT_P90_S:.0f} s"
        )
    return failures


def _cascade_cost(collected: Collected, hours: float) -> dict[str, str]:
    spent: dict[str, Decimal] = {}
    for usage in collected.model_calls:
        if usage.role in CASCADE_ROLES:
            spent[usage.role] = spent.get(usage.role, Decimal(0)) + Decimal(usage.cost_usd)
    return {
        role: str((cost / Decimal(str(hours))).quantize(Decimal("0.0001")))
        for role, cost in sorted(spent.items())
    }


def _triggers(collected: Collected, labels: Labels) -> dict[str, Any] | None:
    if not labels.triggers:
        return None
    label_of = {t.trigger_id: t.label_id for t in collected.triggers if t.trigger_id}
    ran = {t.label_id: t for t in collected.triggers}
    raised: dict[str, list[AlertRecord]] = {}
    for alert in collected.alerts:
        if alert.trigger_id in label_of:
            raised.setdefault(label_of[alert.trigger_id], []).append(alert)
    score = score_triggers(
        labels.triggers,
        {label: [a.stream_time for a in alerts] for label, alerts in raised.items()},
        duration_s=collected.duration_s,
    )
    latency = _spread(
        [
            (a.created_at - a.source_created_at).total_seconds()
            for alerts in raised.values()
            for a in alerts
        ]
    )
    started = collected.playback_started_at
    end_to_end = None
    if collected.pace == "realtime" and started is not None:
        created = {
            (label, a.stream_time): a.created_at for label, alerts in raised.items() for a in alerts
        }
        delays = [
            (created[(result.id, hit.alert_at)] - started).total_seconds() - hit.at
            for result in score.triggers
            for hit in result.hits
        ]
        end_to_end = {
            **_spread(delays),
            **{
                f"within_{limit}_s": sum(d <= limit for d in delays) / len(delays)
                if delays
                else None
                for limit in SPEED_WITHIN_S
            },
        }
    hours = collected.duration_s / 3600
    counts = collected.evaluations
    scored = asdict(score)
    for result in scored["triggers"]:
        run = ran.get(result["id"])
        result["compiled"] = run.compiled if run else None
        result["error"] = run.error if run else "not part of this run"
    return {
        **scored,
        "latency": latency,
        "end_to_end": end_to_end,
        "escalation": {
            "verified": counts.verified,
            "escalated": counts.escalated,
            "rate": counts.escalated / counts.verified if counts.verified else None,
        },
        "cascade_cost_per_stream_hour": _cascade_cost(collected, hours),
        "failures": _failures(
            score.precision, score.recall, end_to_end["p90_s"] if end_to_end else None
        ),
    }


def _unprompted(collected: Collected, labels: Labels) -> dict[str, Any]:
    hours = collected.duration_s / 3600
    alerts = [a for a in collected.alerts if a.kind in UNPROMPTED_KINDS]
    share = near_share(labels, [a.stream_time for a in alerts], NEAR_S)
    failures = []
    if share is not None and share < MIN_NEAR_SHARE:
        failures.append(
            f"only {share:.0%} of automatic and hype alerts are within {NEAR_S:.0f} s of a"
            f" labeled moment or hype peak, below {MIN_NEAR_SHARE:.0%}"
        )
    return {
        "per_stream_hour": {
            kind: sum(a.kind == kind for a in alerts) / hours for kind in UNPROMPTED_KINDS
        },
        "cap": TriggersSettings().unprompted_per_hour,
        "alerts": len(alerts),
        "near_label_share": share,
        "failures": failures,
    }


def threshold_failures(report: dict[str, Any]) -> list[str]:
    return [
        failure
        for section in ("triggers", "unprompted")
        for failure in (report["scores"].get(section) or {}).get("failures", [])
    ]


def passed(report: dict[str, Any]) -> bool:
    complete = report["collected"]["status"] == "complete"
    return bool(complete and not threshold_failures(report))


def build_report(collected: Collected, labels: Labels) -> dict[str, Any]:
    moments = [
        MomentView(m.id, m.start, m.title, m.detail, tuple(m.quotes)) for m in collected.moments
    ]
    latency = collected.latency_s
    return {
        "report_version": REPORT_VERSION,
        "collected": collected.model_dump(mode="json"),
        "scores": {
            "moments": asdict(score_moments(labels, moments)),
            "hype": _hype(collected, labels),
            "triggers": _triggers(collected, labels),
            "unprompted": _unprompted(collected, labels),
            "feedback": {f.kind: {"up": f.up, "down": f.down} for f in collected.feedback},
            "cost": _cost(collected),
            "latency": {
                "count": len(latency),
                "median_s": percentile(latency, 50),
                "p90_s": percentile(latency, 90),
            },
        },
    }


def write_report(results_dir: Path, report: dict[str, Any]) -> Path:
    collected = report["collected"]
    path = results_dir / str(collected["set_name"]) / f"{collected['run_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return path


def read_report(path: Path) -> dict[str, Any]:
    report: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return report


def find_report(results_dir: Path, run_id: str) -> Path:
    found = sorted(results_dir.glob(f"*/{run_id}.json"))
    if not found:
        raise FileNotFoundError(f"no report for run {run_id!r} under {results_dir}")
    return found[0]


def _ratio(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def _seconds(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f} s"


def _clock(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}"


def _precision(moments: dict[str, Any]) -> str:
    if moments["precision"] is not None:
        return f", precision {_ratio(moments['precision'])}"
    reason = "no moments" if moments["exhaustive"] else "labels not exhaustive"
    return f", precision n/a ({reason})"


def _moment_lines(moments: dict[str, Any]) -> list[str]:
    timing = moments["timing_error"]
    hit_count = len(moments["hits"])
    lines = [
        f"moments: recall {hit_count}/{moments['label_count']} ({_ratio(moments['recall'])})"
        f", timing error median {_seconds(timing['median_s'])} p90 {_seconds(timing['p90_s'])}"
        f", bias {_seconds(timing.get('bias_s'))}"
        f", duplicates {len(moments['duplicates'])}" + _precision(moments)
    ]
    for hit in moments["hits"]:
        lines.append(
            f"  hit   {hit['label_id']}: {hit['title']!r} at {_clock(hit['start'])}"
            f" ({hit['error_s']:+.1f} s)"
        )
    lines += [f"  miss  {label_id}" for label_id in moments["misses"]]
    for duplicate in moments["duplicates"]:
        lines.append(f"  dup   {duplicate['label_id']}: {len(duplicate['moment_ids'])} moments")
    if moments["unmatched"]:
        lines.append(f"  {len(moments['unmatched'])} moments matched no label (not counted wrong):")
        lines += [f"    {_clock(u['start'])} {u['title']!r}" for u in moments["unmatched"]]
    return lines


def _hype_lines(hype: dict[str, Any]) -> list[str]:
    if not hype["available"]:
        return [f"hype: unavailable ({hype['reason']})"]
    timing = hype["timing_error"]
    lines = [
        f"hype: {hype['point_count']} points, {len(hype['peaks'])} peaks"
        f", peak recall {_ratio(hype['recall'])}, precision {_ratio(hype['precision'])}"
        f", timing error median {_seconds(timing['median_s'])} p90 {_seconds(timing['p90_s'])}"
        f", bias {_seconds(timing.get('bias_s'))}"
        f", {len(hype['peaks_in_quiet'])} in quiet ranges"
    ]
    lines += [f"  missed peak at {_clock(at)}" for at in hype["missed"]]
    lines += [f"  unlabeled peak at {_clock(at)}" for at in hype["unmatched_peaks"]]
    return lines


def _trigger_lines(triggers: dict[str, Any]) -> list[str]:
    timing = triggers["timing_error"]
    latency = triggers["latency"]
    escalation = triggers["escalation"]
    costs = ", ".join(
        f"{role} ${cost}" for role, cost in triggers["cascade_cost_per_stream_hour"].items()
    )
    lines = [
        f"triggers: precision {_ratio(triggers['precision'])}, recall {_ratio(triggers['recall'])}"
        f", timing error median {_seconds(timing['median_s'])} p90 {_seconds(timing['p90_s'])}"
        f", bias {_seconds(timing['bias_s'])}"
        f", {triggers['false_alerts_per_hour']:.1f} false alerts per stream-hour",
        f"  macro precision {_ratio(triggers['macro_precision'])}"
        f", recall {_ratio(triggers['macro_recall'])}; false alerts: "
        + ", ".join(f"{count} {kind}" for kind, count in triggers["false_by_class"].items()),
    ]
    for result in triggers["triggers"]:
        lines.append(
            f"  {result['id']}: {result['matched']}/{result['occurrences']} found"
            f", {result['alerts']} alerts"
        )
        if result["error"]:
            lines.append(f"    not created: {result['error']}")
        lines += [f"    missed {_clock(at)}" for at in result["missed"]]
        lines += [f"    false alert at {_clock(f['at'])} ({f['kind']})" for f in result["false"]]
    lines.append(
        f"  engine latency p90 {_seconds(latency['p90_s'])} over {latency['count']} alerts"
    )
    if speed := triggers["end_to_end"]:
        shares = ", ".join(
            f"{_ratio(speed[f'within_{limit}_s'])} within {limit} s" for limit in SPEED_WITHIN_S
        )
        lines.append(
            f"  moment to alert median {_seconds(speed['median_s'])}"
            f" p90 {_seconds(speed['p90_s'])}, {shares}"
        )
    lines += [
        f"  escalated to the confirmer {_ratio(escalation['rate'])}"
        f" ({escalation['escalated']} of {escalation['verified']} verifier answers)",
        f"  cascade cost per stream-hour: {costs or 'no calls'}",
    ]
    return lines + [f"  FAIL  {failure}" for failure in triggers["failures"]]


def _unprompted_lines(unprompted: dict[str, Any]) -> list[str]:
    rate = unprompted["per_stream_hour"]
    lines = [
        f"per stream-hour: {rate['automatic']:.1f} automatic and {rate['hype']:.1f} hype alerts"
        f" (cap {unprompted['cap']} together)",
        f"  within {NEAR_S:.0f} s of a labeled moment or peak:"
        f" {_ratio(unprompted['near_label_share'])} of {unprompted['alerts']}",
    ]
    return lines + [f"  FAIL  {failure}" for failure in unprompted["failures"]]


def _feedback_line(feedback: dict[str, Any]) -> str:
    votes = ", ".join(f"{kind} {v['up']} up {v['down']} down" for kind, v in feedback.items())
    return f"feedback stored: {votes or 'none'}"


def format_summary(report: dict[str, Any]) -> str:
    collected = report["collected"]
    scores = report["scores"]
    status = "complete" if collected["status"] == "complete" else "FAILED"
    lines = [
        f"eval {collected['set_name']} run {collected['run_id']}"
        f" ({collected['stream_id']}, {collected['duration_s']:.0f} s) {status}"
    ]
    if collected["failure"]:
        lines.append(f"  {collected['failure']}")
    cost = scores["cost"]
    models = ", ".join(
        f"{m['provider']}:{m['model']} {m['role']} x{m['calls']}" for m in cost["models"]
    )
    pace = collected.get("pace") or "unknown"
    lines += [f"profile {collected['profile']}, pace {pace}; models: {models or 'none called'}"]
    lines += _moment_lines(scores["moments"])
    lines += _hype_lines(scores["hype"])
    if scores.get("triggers"):
        lines += _trigger_lines(scores["triggers"])
    if "unprompted" in scores:
        lines += _unprompted_lines(scores["unprompted"])
        lines.append(_feedback_line(scores["feedback"]))
    roles = ", ".join(
        f"{name} ${role['cost_usd']} x{role['calls']}" for name, role in cost["by_role"].items()
    )
    lines.append(f"cost: ${cost['total_usd']} across {cost['calls']} calls ({roles or 'none'})")
    latency = scores["latency"]
    lines.append(
        f"latency chunk to moment: median {_seconds(latency['median_s'])}"
        f" p90 {_seconds(latency['p90_s'])} over {latency['count']} moments"
    )
    return "\n".join(lines)


def format_prefilter(result: dict[str, Any]) -> str:
    lines = [
        f"prefilter: {result['passes']} passes over {result['chunks']} chunks"
        f" ({_ratio(result['pass_rate'])} of chunk and trigger pairs)"
    ]
    for label_id, trigger in result["triggers"].items():
        lines.append(f"  {label_id}: {trigger['passes']} passes")
        for o in trigger["occurrences"]:
            first = o["first_pass_s"]
            when = "never passed again" if first is None else f"first pass {first:+.0f} s"
            lines.append(f"    {_clock(o['at'])} {when}")
    for label_id in result.get("skipped", []):
        lines.append(f"  {label_id}: not run, no compiled form")
    return "\n".join(lines)


def format_rejudge(result: dict[str, Any]) -> str:
    repeats = result["repeats"]
    lines = []
    for i, repeat in enumerate(repeats, 1):
        score = repeat["score"]
        classes = ", ".join(f"{n} {kind}" for kind, n in score["false_by_class"].items())
        lines.append(
            f"repeat {i}: precision {_ratio(score['precision'])}, recall {_ratio(score['recall'])}"
            f"; false: {classes}; {repeat['calls']} calls ${repeat['cost_usd']}"
            f"; refused an occurrence {repeat['refused_before_any_alert']} times before any alert,"
            f" {repeat['refused_after_an_alert']} after"
        )
    lines.append(
        f"median precision {_ratio(result['median_precision'])},"
        f" recall {_ratio(result['median_recall'])}"
    )
    for label_id, occurrences in result["found"].items():
        for at, count in occurrences.items():
            lines.append(f"  {label_id} {_clock(float(at))}: found in {count}/{len(repeats)}")
    for label_id in result.get("skipped", []):
        lines.append(f"  {label_id}: not scored, no compiled form")
    lines.append(
        "judged one chunk at a time; the worker overlaps them, so live can have more duplicates"
    )
    return "\n".join(lines)


def format_reroute(result: dict[str, Any]) -> str:
    score = result["score"]
    lines = [f"precision {_ratio(score['precision'])}, recall {_ratio(score['recall'])}"]
    for label_id, alerts in result["alerts"].items():
        fired = ", ".join(_clock(at) for at in alerts) or "none"
        unknown = len(result["unknown"][label_id])
        lines.append(f"  {label_id}: alerts {fired}; {unknown} chunks unknown")
    if any(result["unknown"].values()):
        lines.append("unknown chunks need a model answer the run never asked for")
    return "\n".join(lines)


def format_rehype(result: dict[str, Any]) -> str:
    peaks = ", ".join(f"{_clock(p['at'])} ({p['score']})" for p in result["peaks"]) or "none"
    return "\n".join(
        [
            f"peak recall {_ratio(result['recall'])}, precision {_ratio(result['precision'])}",
            f"peaks: {peaks}",
            f"peaks in quiet ranges: {len(result['peaks_in_quiet'])}",
        ]
    )
