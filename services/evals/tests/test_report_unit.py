import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from stakeout_evals.labels import HypePeakLabel, Labels, MomentLabel, Occurrence, TriggerLabel
from stakeout_evals.report import (
    AlertRecord,
    Collected,
    EvaluationCounts,
    FeedbackCount,
    HypeCollected,
    HypeRecord,
    ModelUsage,
    MomentRecord,
    TriggerRecord,
    build_report,
    find_report,
    format_summary,
    passed,
    read_report,
    write_report,
)
from stakeout_evals.store import match_pinned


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


PLAYED = datetime(2026, 1, 1, tzinfo=UTC)


def alert(
    id: str, trigger_id: str | None, stream_time: float, latency_s: float, kind: str = "trigger"
) -> AlertRecord:
    source = PLAYED + timedelta(seconds=stream_time + 2)
    return AlertRecord(
        id=id,
        kind=kind,
        trigger_id=trigger_id,
        stream_time=stream_time,
        source_created_at=source,
        created_at=source + timedelta(seconds=latency_s),
        title="t",
    )


def trigger_labels(*price_at: float) -> Labels:
    price = [Occurrence(at=a) for a in price_at]
    return Labels(
        format_version=1,
        triggers=[
            TriggerLabel(id="price", text="price", occurrences=price),
            TriggerLabel(id="guest", text="guest", occurrences=[]),
        ],
    )


def trigger_run(*alerts: AlertRecord, **overrides: object) -> Collected:
    fields: dict[str, object] = {
        "duration_s": 1800.0,
        "pace": "realtime",
        "playback_started_at": PLAYED,
        "triggers": [
            TriggerRecord(label_id="price", trigger_id="T1", text="price"),
            TriggerRecord(label_id="guest", trigger_id="T2", text="guest"),
        ],
        "alerts": list(alerts),
        "evaluations": EvaluationCounts(verified=4, escalated=1),
        "model_calls": [
            ModelUsage(
                role=role,
                provider="p",
                model="m",
                calls=1,
                errors=0,
                cost_usd=cost,
                unpriced_calls=0,
                input_tokens=1,
                output_tokens=1,
            )
            for role, cost in (("verifier", "0.03"), ("confirmer", "0.01"), ("compiler", "0.5"))
        ],
    }
    return collected(**{**fields, **overrides})


def test_the_report_scores_each_triggers_alerts_under_its_label() -> None:
    run = trigger_run(
        alert("a1", "T1", 100.0, 3.0),
        alert("a2", None, 400.0, 1.0, kind="hype"),
        alert("old", "from-an-earlier-run", 100.0, 500.0),
    )
    scores = build_report(run, trigger_labels(90.0))["scores"]["triggers"]

    assert (scores["precision"], scores["recall"]) == (1.0, 1.0)
    assert scores["latency"] == {"count": 1, "median_s": 3.0, "p90_s": 3.0}
    assert scores["end_to_end"]["p90_s"] == 15.0
    assert scores["end_to_end"]["within_20_s"] == 1.0
    assert scores["escalation"] == {"verified": 4, "escalated": 1, "rate": 0.25}
    assert scores["cascade_cost_per_stream_hour"] == {"confirmer": "0.0200", "verifier": "0.0600"}
    unprompted = build_report(run, trigger_labels(90.0))["scores"]["unprompted"]
    assert unprompted["per_stream_hour"] == {"automatic": 0.0, "hype": 2.0}
    assert scores["failures"] == []
    assert passed(build_report(run, trigger_labels(90.0)))


def test_end_to_end_is_only_reported_for_a_realtime_run() -> None:
    run = trigger_run(alert("a1", "T1", 100.0, 3.0), pace="fast")
    assert build_report(run, trigger_labels(90.0))["scores"]["triggers"]["end_to_end"] is None


@pytest.mark.parametrize(
    ("alerts", "occurrences", "failure"),
    [
        ([alert("a", "T1", 100.0, 1.0), alert("b", "T2", 5.0, 1.0)], (90.0,), "precision"),
        ([alert("a", "T1", 100.0, 1.0)], (90.0, 900.0), "recall"),
        ([alert("a", "T1", 100.0, 8.5)], (90.0,), "moment to alert"),
        ([], (90.0,), "recall"),
        ([alert("b", "T2", 5.0, 1.0)], (), "precision"),
    ],
)
def test_a_missed_threshold_fails_the_run_and_is_named(
    alerts: list[AlertRecord], occurrences: tuple[float, ...], failure: str
) -> None:
    report = build_report(trigger_run(*alerts), trigger_labels(*occurrences))
    [message] = report["scores"]["triggers"]["failures"]
    assert failure in message
    assert not passed(report)
    assert f"FAIL  {message}" in format_summary(report)


def test_a_labeled_trigger_the_run_never_created_counts_as_missed_and_says_why() -> None:
    run = trigger_run(
        triggers=[TriggerRecord(label_id="price", text="price", error="TRIGGER_UNSUPPORTED: no")]
    )
    report = build_report(run, trigger_labels(90.0))
    assert report["scores"]["triggers"]["recall"] == 0.0
    assert "not created: TRIGGER_UNSUPPORTED: no" in format_summary(report)
    assert "not created: not part of this run" in format_summary(report)


def test_a_set_without_trigger_labels_has_no_trigger_section() -> None:
    report = build_report(collected(), labels())
    assert report["scores"]["triggers"] is None
    assert passed(report)
    assert "triggers" not in format_summary(report)


def test_a_run_that_did_not_complete_has_not_passed() -> None:
    assert not passed(build_report(collected(status="failed", failure="x"), labels()))


def unprompted(*times: float, kind: str = "automatic") -> list[AlertRecord]:
    at = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    return [
        AlertRecord(
            id=f"a{n}",
            kind=kind,
            stream_time=t,
            created_at=at,
            source_created_at=at,
            title="t",
        )
        for n, t in enumerate(times)
    ]


@pytest.mark.parametrize(
    ("times", "share", "ok"),
    [((79.0, 400.0), 0.5, True), ((80.0, 400.0, 500.0), 0.0, False), ((), None, True)],
)
def test_half_the_unprompted_alerts_must_be_near_a_labeled_moment_or_peak(
    times: tuple[float, ...], share: float | None, ok: bool
) -> None:
    marked = Labels(format_version=1, moments=[MomentLabel(id="cut", at=19.0, keywords=["x"])])

    report = build_report(collected(alerts=unprompted(*times)), marked)

    assert report["scores"]["unprompted"]["near_label_share"] == share
    assert passed(report) is ok
    assert ("FAIL" in format_summary(report)) is not ok


def test_a_hype_peak_counts_as_a_mark_and_trigger_alerts_do_not_count() -> None:
    marked = Labels(format_version=1, hype_peaks=[HypePeakLabel(at=200.0)])
    alerts = unprompted(210.0, kind="hype") + unprompted(900.0, kind="trigger")

    report = build_report(collected(alerts=alerts), marked)

    assert report["scores"]["unprompted"]["alerts"] == 1
    assert report["scores"]["unprompted"]["near_label_share"] == 1.0
    assert report["scores"]["unprompted"]["per_stream_hour"] == {"automatic": 0.0, "hype": 60.0}


def test_stored_feedback_is_counted_in_the_report() -> None:
    votes = [FeedbackCount(kind="trigger", up=2, down=1)]

    report = build_report(collected(feedback=votes), labels())

    assert report["scores"]["feedback"] == {"trigger": {"up": 2, "down": 1}}
    assert "feedback stored: trigger 2 up 1 down" in format_summary(report)


def test_pinned_forms_are_matched_by_label_id_and_text() -> None:
    labels = trigger_labels(90.0).triggers
    price = TriggerRecord(label_id="price", trigger_id="T1", text="price", compiled={})
    guest = TriggerRecord(label_id="guest", text="guest", error="TRIGGER_UNSUPPORTED: no")
    assert match_pinned(labels, [guest, price]) == [price, guest]
    with pytest.raises(ValueError, match="'guest'"):
        match_pinned(labels, [price, guest.model_copy(update={"text": "reworded"})])
