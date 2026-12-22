import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from stakeout_evals.labels import (
    Occurrence,
    UnsupportedLabelsVersionError,
    parse_clock,
    read_labels,
)


def write(tmp_path: Path, body: dict[str, object]) -> Path:
    (tmp_path / "labels.json").write_text(json.dumps(body))
    return tmp_path


def test_parse_clock_reads_hh_mm_ss() -> None:
    assert parse_clock("00:41:12") == 2472.0
    assert parse_clock("01:00:00") == 3600.0


@pytest.mark.parametrize("text", ["41:12", "00:61:00", "00:00:61", "x", "00:41:12.5", ""])
def test_parse_clock_rejects_anything_else(text: str) -> None:
    with pytest.raises(ValueError, match="HH:MM:SS"):
        parse_clock(text)


def test_labels_apply_defaults_and_convert_times(tmp_path: Path) -> None:
    labels = read_labels(
        write(
            tmp_path,
            {
                "format_version": 1,
                "moments": [
                    {"id": "price", "at": "00:41:12", "keywords": ["Price", "499"]},
                    {"id": "x", "at": "00:00:05", "tolerance_s": 8},
                ],
                "hype_peaks": [{"at": "00:41:20", "size": "big"}],
                "quiet": [{"from": "00:10:00", "to": "00:14:00"}],
            },
        )
    )
    assert labels.exhaustive is False
    assert [(m.id, m.at, m.tolerance_s) for m in labels.moments] == [
        ("price", 2472.0, 20.0),
        ("x", 5.0, 8.0),
    ]
    assert labels.moments[0].keywords == ["Price", "499"]
    assert labels.moments[1].keywords == []
    assert [(p.at, p.tolerance_s, p.size) for p in labels.hype_peaks] == [(2480.0, 30.0, "big")]
    assert [(q.start, q.end) for q in labels.quiet] == [(600.0, 840.0)]


def test_unknown_fields_are_ignored(tmp_path: Path) -> None:
    labels = read_labels(
        write(
            tmp_path,
            {
                "format_version": 1,
                "future": True,
                "moments": [{"id": "a", "at": "00:00:01", "mood": "loud"}],
            },
        )
    )
    assert labels.moments[0].id == "a"


def test_a_newer_format_version_is_refused(tmp_path: Path) -> None:
    with pytest.raises(UnsupportedLabelsVersionError, match="format_version 2"):
        read_labels(write(tmp_path, {"format_version": 2}))


def test_a_missing_format_version_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="format_version"):
        read_labels(write(tmp_path, {"moments": []}))


def test_missing_labels_file_names_the_path(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match=r"labels\.json"):
        read_labels(tmp_path)


def test_a_bad_time_names_the_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="HH:MM:SS"):
        read_labels(write(tmp_path, {"format_version": 1, "moments": [{"id": "a", "at": "5"}]}))


def test_trigger_labels_apply_the_default_tolerance_and_convert_times(tmp_path: Path) -> None:
    labels = read_labels(
        write(
            tmp_path,
            {
                "format_version": 1,
                "triggers": [
                    {
                        "id": "price",
                        "text": "tell me when they announce the price",
                        "occurrences": [{"at": "00:41:12"}, {"at": "00:50:00", "late_s": 90}],
                    },
                    {"id": "guest", "text": "tell me when a guest joins", "occurrences": []},
                ],
            },
        )
    )
    price, guest = labels.triggers
    assert [(o.at, o.early_s, o.late_s) for o in price.occurrences] == [
        (2472.0, 5.0, 60.0),
        (3000.0, 5.0, 90.0),
    ]
    assert guest.occurrences == []


def test_labels_without_triggers_still_read(tmp_path: Path) -> None:
    assert read_labels(write(tmp_path, {"format_version": 1})).triggers == []


@pytest.mark.parametrize(
    "triggers",
    [
        [{"id": "a", "text": "x"}],
        [{"id": "a", "text": "  ", "occurrences": []}],
        [{"id": "a", "text": "x", "occurrences": []}, {"id": "a", "text": "y", "occurrences": []}],
    ],
)
def test_unusable_trigger_labels_are_refused(
    tmp_path: Path, triggers: list[dict[str, object]]
) -> None:
    with pytest.raises(ValueError, match="trigger"):
        read_labels(write(tmp_path, {"format_version": 1, "triggers": triggers}))


@pytest.mark.parametrize("key", ["tolerance_s", "late"])
def test_an_unknown_key_on_an_occurrence_is_refused(key: str) -> None:
    with pytest.raises(ValidationError, match=key):
        Occurrence.model_validate({"at": "00:00:05", key: 8})
