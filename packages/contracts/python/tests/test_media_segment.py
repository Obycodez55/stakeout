import copy
from typing import Any

import pytest
from pydantic import ValidationError

from stakeout_contracts import MediaSegment

VALID: dict[str, Any] = {
    "stream_id": "yt:abc123",
    "source": "server",
    "capture_id": "cap-1",
    "seq": 0,
    "stream_time": 12.5,
    "wall_time": "2026-01-01T00:00:00Z",
    "audio": {
        "uri": "s3://audio/1.opus",
        "codec": "opus",
        "sample_rate": 48000,
        "duration": 5.0,
    },
    "frames": [{"uri": "s3://frames/1.jpg", "stream_time": 12.5, "reason": "scheduled"}],
}


def payload(**changes: Any) -> dict[str, Any]:
    data = copy.deepcopy(VALID)
    data.update(changes)
    return data


def test_valid_segment_parses() -> None:
    segment = MediaSegment.model_validate(VALID)
    assert segment.seq == 0
    assert segment.audio.duration == 5.0


def test_replay_segment_parses() -> None:
    segment = MediaSegment.model_validate(
        payload(stream_id="replay:basketball-final:run-7", source="file")
    )
    assert segment.stream_id == "replay:basketball-final:run-7"


def test_old_consumer_tolerates_additive_change() -> None:
    data = payload(stream_id="kick:somechannel/42", source="satellite", new_field={"a": 1})
    data["audio"].update(codec="aac", sample_rate=44100, new_audio_field=True)
    data["frames"][0].update(reason="motion", new_frame_field=1)

    segment = MediaSegment.model_validate(data)

    assert segment.stream_id == "kick:somechannel/42"
    assert segment.source == "satellite"
    assert segment.audio.codec == "aac"
    assert segment.audio.sample_rate == 44100
    assert segment.frames is not None
    assert segment.frames[0].reason == "motion"


def test_known_values_still_parse() -> None:
    segment = MediaSegment.model_validate(payload(source="extension"))
    assert segment.source == "extension"
    assert segment.audio.codec == "opus"
    assert segment.audio.sample_rate == 48000
    assert segment.frames is not None
    assert segment.frames[0].reason == "scheduled"


@pytest.mark.parametrize(
    "data",
    [
        payload(seq=-1),
        payload(stream_time=-0.1),
        payload(audio={**VALID["audio"], "duration": 0}),
        payload(audio={**VALID["audio"], "duration": -1}),
        payload(frames=[{**VALID["frames"][0], "stream_time": -1}]),
    ],
)
def test_closed_facts_are_strict(data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        MediaSegment.model_validate(data)


@pytest.mark.parametrize(
    "field", ["stream_id", "source", "capture_id", "seq", "stream_time", "wall_time", "audio"]
)
def test_missing_required_field_is_rejected(field: str) -> None:
    data = payload()
    del data[field]
    with pytest.raises(ValidationError):
        MediaSegment.model_validate(data)
