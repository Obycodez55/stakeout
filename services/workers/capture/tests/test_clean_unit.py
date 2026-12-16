from datetime import timedelta

import pytest

from stakeout_capture.clean import RUN_TABLES, parse_older_than, parse_replay_stream_id
from stakeout_shared import db


def test_older_than_takes_days_hours_and_minutes() -> None:
    assert parse_older_than("7d") == timedelta(days=7)
    assert parse_older_than("12h") == timedelta(hours=12)
    assert parse_older_than("90m") == timedelta(minutes=90)


@pytest.mark.parametrize("text", ["7", "d", "7w", "-1d", "1.5d", ""])
def test_older_than_rejects_anything_else(text: str) -> None:
    with pytest.raises(ValueError, match="older-than"):
        parse_older_than(text)


def test_a_replay_stream_id_splits_into_set_and_run() -> None:
    assert parse_replay_stream_id("replay:_synthetic:ab12") == ("_synthetic", "ab12")
    assert parse_replay_stream_id("replay:odd:name:run-1") == ("odd:name", "run-1")


@pytest.mark.parametrize("stream_id", ["yt:abc", "replay:", "replay:onlyone", "replay::run"])
def test_other_stream_ids_are_not_replay_runs(stream_id: str) -> None:
    assert parse_replay_stream_id(stream_id) is None


def test_every_table_with_a_stream_column_is_cleaned_before_streams() -> None:
    names = [table.__tablename__ for table in RUN_TABLES]
    assert names == [
        "alerts",
        "follows",
        "triggers",
        "trigger_evaluations",
        "hype_points",
        "chat_windows",
        "audio_energy",
        "moments",
        "fuser_runs",
        "summaries",
        "transcript_chunks",
        "capture_sessions",
    ]
    owned = {
        table.name
        for table in db.Base.metadata.sorted_tables
        if "stream_id" in table.columns and table.name not in ("streams", "model_calls")
    }
    assert owned == set(names)
