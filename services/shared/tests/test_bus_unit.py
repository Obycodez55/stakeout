import json
from datetime import UTC, datetime

import pytest
import structlog
from pydantic import ValidationError

from stakeout_contracts import Audio
from stakeout_shared.bus import (
    build_dlq_entry,
    dlq_stream,
    encode_envelope,
    format_entry,
    log_unknown_value,
)
from stakeout_shared.settings import BusSettings


def test_envelope_has_exactly_type_id_data_for_a_model() -> None:
    audio = Audio(uri="s3://a", codec="opus", sample_rate=48000, duration=2.0)
    envelope = encode_envelope("Audio", "m1", audio)
    assert set(envelope) == {"type", "id", "data"}
    assert envelope["type"] == "Audio"
    assert envelope["id"] == "m1"
    assert json.loads(envelope["data"])["codec"] == "opus"


def test_envelope_accepts_a_dict() -> None:
    envelope = encode_envelope("X", "m2", {"a": 1})
    assert json.loads(envelope["data"]) == {"a": 1}


def test_dlq_entry_keeps_the_original_fields_and_adds_failure_details() -> None:
    original = {"type": "X", "id": "m1", "data": "{}"}
    failed_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    entry = build_dlq_entry(original, "boom", "transcribe", 3, failed_at, "stakeout.x.y")
    assert {k: entry[k] for k in original} == original
    assert entry["error"] == "boom"
    assert entry["stage"] == "transcribe"
    assert entry["deliveries"] == "3"
    assert entry["failed_at"] == "2026-01-02T03:04:05+00:00"
    assert entry["source_stream"] == "stakeout.x.y"
    assert original == {"type": "X", "id": "m1", "data": "{}"}


def test_dlq_stream_name() -> None:
    assert dlq_stream("transcribe") == "stakeout.transcribe.dlq"


def test_bus_defaults() -> None:
    bus = BusSettings()
    assert (bus.retention_hours, bus.max_deliveries) == (48, 5)
    assert bus.claim_idle_seconds == 30
    assert bus.lag_log_interval_seconds == 30


def test_bus_rejects_nonsense() -> None:
    with pytest.raises(ValidationError):
        BusSettings(max_deliveries=0)


def test_log_unknown_value() -> None:
    with structlog.testing.capture_logs() as logs:
        log_unknown_value("source", "carrier-pigeon")
    assert logs == [
        {
            "event": "bus.unknown_value",
            "log_level": "info",
            "field": "source",
            "value": "carrier-pigeon",
        }
    ]


def test_format_entry_shows_type_id_and_data() -> None:
    line = format_entry("1-0", {b"type": b"X", b"id": b"m1", b"data": b"{}"})
    assert line == "1-0  X  m1  {}"
