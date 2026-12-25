import pytest

from stakeout_evals.labels import (
    HypePeakLabel,
    Labels,
    MomentLabel,
    Occurrence,
    QuietRange,
    Recap,
    TriggerLabel,
)
from stakeout_evals.scoring import (
    FalseAlert,
    HypePoint,
    MomentView,
    find_peaks,
    percentile,
    score_hype,
    score_moments,
    score_triggers,
)


def label(
    id: str, at: float, keywords: list[str] | None = None, tolerance: float = 20
) -> MomentLabel:
    return MomentLabel(id=id, at=at, tolerance_s=tolerance, keywords=keywords or [])


def moment(id: str, start: float, title: str = "", detail: str = "", *quotes: str) -> MomentView:
    return MomentView(id=id, start=start, title=title, detail=detail, quotes=quotes)


def labels(*moments: MomentLabel, exhaustive: bool = False) -> Labels:
    return Labels(format_version=1, exhaustive=exhaustive, moments=list(moments))


def test_percentile_interpolates() -> None:
    assert percentile([], 50) is None
    assert percentile([4.0], 90) == 4.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.5
    assert percentile([0.0, 10.0], 90) == pytest.approx(9.0)


def test_a_moment_matches_on_time_and_a_keyword_in_the_title() -> None:
    score = score_moments(
        labels(label("price", 100, ["price"])), [moment("m1", 110, "The PRICE reveal")]
    )
    [hit] = score.hits
    assert (hit.label_id, hit.moment_id, hit.error_s) == ("price", "m1", 10.0)
    assert score.recall == 1.0


def test_keywords_match_detail_and_evidence_quotes_case_insensitively() -> None:
    by_detail = score_moments(
        labels(label("a", 0, ["Four99"])), [moment("m", 0, "x", "it is four99")]
    )
    by_quote = score_moments(
        labels(label("a", 0, ["four99"])), [moment("m", 0, "x", "y", "only FOUR99 today")]
    )
    assert by_detail.recall == 1.0
    assert by_quote.recall == 1.0


def test_a_label_with_no_keywords_matches_on_time_alone() -> None:
    assert score_moments(labels(label("a", 50)), [moment("m", 60)]).recall == 1.0


def test_a_moment_outside_the_tolerance_or_without_the_keyword_is_a_miss() -> None:
    late = score_moments(labels(label("a", 100, ["x"])), [moment("m", 121, "x")])
    wrong = score_moments(labels(label("a", 100, ["x"])), [moment("m", 100, "y")])
    assert late.recall == wrong.recall == 0.0
    assert late.misses == wrong.misses == ["a"]


def test_the_tolerance_is_inclusive_and_per_label() -> None:
    assert score_moments(labels(label("a", 100, [], 20)), [moment("m", 120)]).recall == 1.0
    assert score_moments(labels(label("a", 100, [], 5)), [moment("m", 110)]).recall == 0.0


def test_timing_error_is_summarised_over_hits() -> None:
    score = score_moments(
        labels(label("a", 100), label("b", 200), label("c", 300)),
        [moment("m1", 95), moment("m2", 210), moment("m3", 300)],
    )
    assert score.timing_error.count == 3
    assert score.timing_error.median_s == 5.0
    assert score.timing_error.p90_s == pytest.approx(9.0)
    assert [h.error_s for h in score.hits] == [-5.0, 10.0, 0.0]


def test_a_label_matched_by_two_moments_counts_as_a_duplicate() -> None:
    score = score_moments(
        labels(label("a", 100, ["x"])),
        [moment("m1", 100, "x"), moment("m2", 105, "x again")],
    )
    assert score.recall == 1.0
    assert [(d.label_id, d.moment_ids) for d in score.duplicates] == [("a", ["m1", "m2"])]
    assert score.hits[0].moment_id == "m1"


def test_precision_only_exists_when_the_labels_are_exhaustive() -> None:
    moments = [moment("m1", 100, "x"), moment("m2", 500, "unlabeled")]
    open_set = score_moments(labels(label("a", 100, ["x"])), moments)
    exhaustive = score_moments(labels(label("a", 100, ["x"]), exhaustive=True), moments)
    assert open_set.precision is None
    assert exhaustive.precision == 0.5
    assert [u.id for u in open_set.unmatched] == ["m2"]
    assert [u.id for u in exhaustive.unmatched] == ["m2"]


def test_a_duplicate_is_not_counted_as_a_wrong_moment() -> None:
    score = score_moments(
        labels(label("a", 100), exhaustive=True), [moment("m1", 100), moment("m2", 101)]
    )
    assert score.precision == 1.0


def test_no_labels_and_no_moments_give_no_ratios() -> None:
    score = score_moments(labels(), [])
    assert (score.recall, score.precision) == (None, None)
    assert score.timing_error.median_s is None


def point(start: float, score: int) -> HypePoint:
    return HypePoint(window_start=start, window_end=start + 10, score=score)


def series(scores: list[int]) -> list[HypePoint]:
    return [point(i * 10.0, s) for i, s in enumerate(scores)]


def test_peaks_are_local_maxima_at_or_above_seventy() -> None:
    peaks = find_peaks(series([10, 30, 72, 40, 69, 20, 90, 20]))
    assert [(p.at, p.score) for p in peaks] == [(60.0, 90)]


def test_peaks_closer_than_sixty_seconds_keep_the_higher_one() -> None:
    peaks = find_peaks(series([10, 75, 10, 80, 10, 10, 10, 10, 10, 85, 10]))
    assert [(p.at, p.score) for p in peaks] == [(30.0, 80), (90.0, 85)]


def test_a_plateau_is_one_peak_at_its_start() -> None:
    peaks = find_peaks(series([10, 80, 80, 80, 10]))
    assert [(p.at, p.score) for p in peaks] == [(10.0, 80)]


def test_a_peak_at_the_edge_counts() -> None:
    assert [p.at for p in find_peaks(series([90, 10, 10]))] == [0.0]
    assert [p.at for p in find_peaks(series([10, 10, 90]))] == [20.0]


def hype_labels(*peaks: tuple[float, float], quiet: tuple[float, float] | None = None) -> Labels:
    return Labels(
        format_version=1,
        hype_peaks=[HypePeakLabel(at=at, tolerance_s=tol) for at, tol in peaks],
        quiet=[QuietRange(start=quiet[0], end=quiet[1])] if quiet else [],
    )


def test_peak_recall_precision_and_timing_error() -> None:
    points = series([10] * 3 + [90] + [10] * 20 + [80] + [10] * 5)
    score = score_hype(hype_labels((35, 30), (500, 30)), points)
    assert [p.at for p in score.peaks] == [30.0, 240.0]
    assert score.recall == 0.5
    assert score.precision == 0.5
    assert score.timing_error.median_s == 5.0
    assert score.missed == [500.0]
    assert score.unmatched_peaks == [240.0]


def test_peaks_inside_a_quiet_range_are_reported() -> None:
    points = series([10, 10, 95, 10] + [10] * 12)
    score = score_hype(hype_labels(quiet=(10, 40)), points)
    assert [p.at for p in score.peaks_in_quiet] == [20.0]
    assert score.recall is None
    assert score.precision is None


def test_the_hype_score_with_no_points_has_no_ratios() -> None:
    score = score_hype(hype_labels((10, 30)), [])
    assert score.peaks == []
    assert score.recall == 0.0
    assert score.precision is None


def trigger(id: str, *at: float) -> TriggerLabel:
    occurrences = [Occurrence(at=a) for a in at]
    return TriggerLabel(id=id, text=f"tell me about {id}", occurrences=occurrences)


def test_an_alert_inside_the_window_is_right_and_one_outside_is_false_and_a_miss() -> None:
    score = score_triggers(
        [trigger("price", 100), trigger("guest", 500)],
        {"price": [160.0], "guest": [561.0]},
        duration_s=1800,
    )
    assert (score.precision, score.recall) == (0.5, 0.5)
    price, guest = score.triggers
    assert (price.matched, price.alerts, price.missed, price.false) == (1, 1, [], [])
    assert (guest.matched, guest.alerts, guest.missed) == (0, 1, [500.0])
    assert guest.false == [FalseAlert(561.0, "other")]
    assert score.false_alerts_per_hour == 2.0


def test_each_occurrence_matches_at_most_one_alert() -> None:
    score = score_triggers([trigger("price", 100)], {"price": [95.0, 101.0]}, duration_s=3600)
    assert (score.precision, score.recall) == (0.5, 1.0)
    assert score.triggers[0].false == [FalseAlert(101.0, "duplicate")]


def test_overlapping_windows_are_matched_so_neither_occurrence_is_lost() -> None:
    occurrences = [Occurrence(at=100, late_s=60), Occurrence(at=130, late_s=5)]
    label = TriggerLabel(id="a", text="a", occurrences=occurrences)
    score = score_triggers([label], {"a": [128.0, 150.0]}, duration_s=600)
    assert (score.precision, score.recall) == (1.0, 1.0)


def test_an_alert_is_credited_to_the_closest_occurrence_not_the_earliest() -> None:
    score = score_triggers([trigger("a", 135, 185)], {"a": [186.0]}, duration_s=600)
    [result] = score.triggers
    assert [(h.at, h.alert_at) for h in result.hits] == [(185.0, 186.0)]
    assert result.missed == [135.0]


def test_the_closest_occurrence_is_not_taken_at_the_cost_of_a_match() -> None:
    score = score_triggers([trigger("a", 100, 130)], {"a": [128.0, 185.0]}, duration_s=600)
    assert [(h.at, h.alert_at) for h in score.triggers[0].hits] == [(100.0, 128.0), (130.0, 185.0)]


def test_timing_error_is_alert_time_minus_the_occurrence() -> None:
    score = score_triggers(
        [trigger("a", 100, 200, 300)], {"a": [96.0, 210.0, 320.0]}, duration_s=600
    )
    assert score.timing_error.median_s == 10.0
    assert score.timing_error.p90_s == pytest.approx(18.0)
    assert score.timing_error.bias_s == 10.0


def test_the_window_runs_from_early_s_before_to_late_s_after() -> None:
    hit = score_triggers([trigger("a", 100, 300)], {"a": [95.0, 360.0]}, duration_s=600)
    miss = score_triggers([trigger("a", 100, 300)], {"a": [94.0, 361.0]}, duration_s=600)
    assert (hit.recall, miss.recall) == (1.0, 0.0)


def test_false_alerts_are_classed_as_duplicate_recap_or_other() -> None:
    recaps = [Recap(at=500), Recap(start=900, end=960)]
    label = TriggerLabel(id="a", text="a", occurrences=[Occurrence(at=100)], recaps=recaps)
    score = score_triggers([label], {"a": [100.0, 130.0, 530.0, 950.0, 700.0]}, duration_s=3600)
    assert score.false_by_class == {"duplicate": 1, "recap": 2, "other": 1}


def test_a_recap_is_a_point_or_a_segment() -> None:
    for fields in ({}, {"start": 1}, {"at": 1, "start": 1, "end": 2}):
        with pytest.raises(ValueError, match="either"):
            Recap(**fields)


def test_macro_scores_weigh_each_trigger_equally() -> None:
    score = score_triggers(
        [trigger("busy", 100, 300, 500), trigger("rare", 700)],
        {"busy": [100.0, 300.0, 500.0]},
        duration_s=900,
    )
    assert (score.recall, score.macro_recall) == (0.75, 0.5)
    assert score.macro_precision == 1.0


def test_any_alert_from_a_negative_trigger_is_false() -> None:
    score = score_triggers([trigger("guest")], {"guest": [5.0]}, duration_s=600)
    assert (score.precision, score.recall) == (0.0, None)


def test_quiet_negative_triggers_give_no_precision_or_recall() -> None:
    score = score_triggers([trigger("guest")], {}, duration_s=600)
    assert (score.precision, score.recall, score.false_alerts_per_hour) == (None, None, 0.0)
