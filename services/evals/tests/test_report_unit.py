import json
from pathlib import Path

import pytest

from stakeout_evals.labels import Labels, MomentLabel
from stakeout_evals.report import (
    Collected,
    HypeCollected,
    HypeRecord,
    ModelUsage,
    MomentRecord,
    build_report,
    find_report,
    format_summary,
    read_report,
    write_report,
)


def collected(**overrides: object) -> Collected:
    base = Collected(
        set_name="_synthetic",
        run_id="r1",
        stream_id="replay:_synthetic:r1",
        duration_s=60.0,
        status="complete",
        profile="local",
        moments=[
            MomentRecord(
                id="m1",
                start=20.0,
                end=25.0,
                kind="scene",
                title="Scene change",
                detail="The picture cuts.",
                quotes=["cut"],
            ),
            MomentRecord(
                id="m2", start=300.0, end=305.0, kind="x", title="Stray", detail="", quotes=[]
            ),
        ],
        hype=HypeCollected(available=True, points=[]),
        model_calls=[
            ModelUsage(
                role="fuser",
                provider="ollama",
                model="qwen",
                calls=3,
                errors=1,
                cost_usd="0.0100",
                unpriced_calls=0,
                input_tokens=900,
                output_tokens=80,
            ),
            ModelUsage(
                role="notes",
                provider="ollama",
                model="qwen",
                calls=2,
                errors=0,
                cost_usd="0.0000",
                unpriced_calls=0,
                input_tokens=100,
                output_tokens=10,
            ),
        ],
        latency_s=[2.0, 4.0],
    )
    return base.model_copy(update=overrides)


def labels() -> Labels:
    return Labels(
        format_version=1,
        moments=[
            MomentLabel(id="cut", at=19.0, keywords=["scene"]),
            MomentLabel(id="gone", at=100.0, keywords=["x"]),
        ],
    )


def test_the_report_scores_moments_cost_and_latency() -> None:
    report = build_report(collected(), labels())
    moments = report["scores"]["moments"]
    assert moments["recall"] == 0.5
    assert moments["misses"] == ["gone"]
    assert [u["id"] for u in moments["unmatched"]] == ["m2"]
    assert report["scores"]["cost"]["total_usd"] == "0.0100"
    assert report["scores"]["cost"]["calls"] == 5
    assert report["scores"]["cost"]["by_role"]["fuser"] == {
        "calls": 3,
        "errors": 1,
        "cost_usd": "0.0100",
        "unpriced_calls": 0,
    }
    assert report["scores"]["latency"] == {"count": 2, "median_s": 3.0, "p90_s": pytest.approx(3.8)}
    assert report["collected"]["profile"] == "local"


def test_hype_without_points_is_scored_when_the_endpoint_exists() -> None:
    report = build_report(collected(), labels())
    assert report["scores"]["hype"]["available"] is True
    assert report["scores"]["hype"]["peaks"] == []


def test_hype_is_unavailable_with_its_reason() -> None:
    gone = collected(hype=HypeCollected(available=False, reason="the API has no /hype endpoint"))
    report = build_report(gone, labels())
    assert report["scores"]["hype"] == {
        "available": False,
        "reason": "the API has no /hype endpoint",
    }


def test_hype_points_become_peaks() -> None:
    points = [
        HypeRecord(window_start=s * 10.0, window_end=s * 10.0 + 10, score=sc)
        for s, sc in enumerate([10, 90, 10])
    ]
    report = build_report(collected(hype=HypeCollected(available=True, points=points)), labels())
    assert [p["at"] for p in report["scores"]["hype"]["peaks"]] == [10.0]


def test_the_report_round_trips_through_its_file(tmp_path: Path) -> None:
    report = build_report(collected(), labels())
    path = write_report(tmp_path, report)
    assert path == tmp_path / "_synthetic" / "r1.json"
    assert read_report(path)["collected"]["run_id"] == "r1"
    assert Collected.model_validate(read_report(path)["collected"]) == collected()


def test_find_report_looks_the_run_id_up_across_sets(tmp_path: Path) -> None:
    path = write_report(tmp_path, build_report(collected(), labels()))
    assert find_report(tmp_path, "r1") == path
    with pytest.raises(FileNotFoundError, match="nope"):
        find_report(tmp_path, "nope")


def test_the_summary_lists_hits_misses_and_what_is_not_scored() -> None:
    text = format_summary(build_report(collected(), labels()))
    assert "_synthetic" in text and "r1" in text
    assert "profile local" in text
    assert "recall 1/2" in text
    assert "miss  gone" in text
    assert "hit   cut" in text
    assert "precision n/a" in text
    assert "Stray" in text
    assert "$0.0100" in text
    assert "hype: unavailable" not in text


def test_the_summary_says_when_a_run_failed() -> None:
    failed = collected(status="failed", failure="timed out after 300 s waiting for the fuser")
    text = format_summary(build_report(failed, labels()))
    assert "FAILED" in text
    assert "timed out after 300 s" in text


def test_the_report_json_is_plain(tmp_path: Path) -> None:
    path = write_report(tmp_path, build_report(collected(), labels()))
    assert json.loads(path.read_text())["report_version"] == 1


def test_the_summary_blames_the_labels_only_when_they_are_not_exhaustive() -> None:
    exhaustive = Labels(format_version=1, exhaustive=True)
    open_set = Labels(format_version=1)
    empty = collected(moments=[])
    assert "precision n/a (no moments)" in format_summary(build_report(empty, exhaustive))
    assert "precision n/a (labels not exhaustive)" in format_summary(build_report(empty, open_set))
