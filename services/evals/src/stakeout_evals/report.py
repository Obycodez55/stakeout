import json
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from stakeout_evals.labels import Labels
from stakeout_evals.scoring import (
    HypePoint,
    MomentView,
    percentile,
    score_hype,
    score_moments,
)

REPORT_VERSION = 1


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
