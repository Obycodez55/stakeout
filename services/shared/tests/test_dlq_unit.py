import pytest

from stakeout_shared.dlq import DlqEntry, parse_entry, plan_redrive


def entry(entry_id: str, **fields: str) -> DlqEntry:
    base = {
        "type": "Ping",
        "id": f"m-{entry_id}",
        "data": "{}",
        "error": "boom",
        "stage": "test",
        "deliveries": "5",
        "failed_at": "2026-01-02T03:04:05+00:00",
        "source_stream": "stakeout.test.ping",
    }
    return parse_entry(entry_id, {**base, **fields})


def test_parse_entry_reads_the_envelope_and_failure_details() -> None:
    parsed = parse_entry(
        b"1-0",
        {
            b"type": b"Ping",
            b"id": b"m1",
            b"data": b'{"n": 1}',
            b"error": b"boom",
            b"deliveries": b"5",
            b"failed_at": b"2026-01-02T03:04:05+00:00",
            b"source_stream": b"stakeout.test.ping",
        },
    )
    assert parsed.entry_id == "1-0"
    assert (parsed.type, parsed.id, parsed.data) == ("Ping", "m1", '{"n": 1}')
    assert parsed.source_stream == "stakeout.test.ping"
    assert parsed.error == "boom"


def test_parse_entry_tolerates_entries_written_before_source_stream() -> None:
    parsed = parse_entry("1-0", {"type": "Ping", "id": "m1", "data": "{}"})
    assert parsed.source_stream is None
    assert parsed.error == ""


def test_plan_picks_the_named_entries_and_reports_unknown_ids() -> None:
    entries = [entry("1-0"), entry("2-0"), entry("3-0")]
    plan = plan_redrive(entries, entry_ids=["2-0", "9-0"], select_all=False)
    assert [e.entry_id for e, _ in plan.items] == ["2-0"]
    assert plan.missing == ["9-0"]


def test_plan_all_filters_by_type() -> None:
    entries = [entry("1-0"), entry("2-0", type="Pong"), entry("3-0")]
    plan = plan_redrive(entries, entry_ids=[], select_all=True, type="Ping")
    assert [e.entry_id for e, _ in plan.items] == ["1-0", "3-0"]


def test_plan_targets_the_entrys_own_source_stream() -> None:
    plan = plan_redrive([entry("1-0")], entry_ids=[], select_all=True)
    assert plan.items[0][1] == "stakeout.test.ping"


def test_an_entry_without_a_source_stream_needs_the_stream_option() -> None:
    old = parse_entry("1-0", {"type": "Ping", "id": "m1", "data": "{}"})
    plan = plan_redrive([old], entry_ids=[], select_all=True)
    assert plan.items == []
    assert [e.entry_id for e, _ in plan.skipped] == ["1-0"]
    assert "--stream" in plan.skipped[0][1]

    forced = plan_redrive([old], entry_ids=[], select_all=True, stream="stakeout.test.ping")
    assert forced.items == [(old, "stakeout.test.ping")]


def test_naming_neither_entries_nor_all_is_an_error() -> None:
    with pytest.raises(ValueError, match="--entry or --all"):
        plan_redrive([entry("1-0")], entry_ids=[], select_all=False)
