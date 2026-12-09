import pytest
from pydantic import ValidationError

from stakeout_contracts import TranscriptChunk

CHUNK = {
    "stream_id": "yt:4t4AQ15yj1M",
    "capture_id": "cap-1",
    "seq": 3,
    "stream_time_start": 15.0,
    "stream_time_end": 20.0,
    "text": "and that's the final boss",
    "has_speech": True,
    "language": "en",
    "created_at": "2026-12-08T21:00:00Z",
}


def test_a_silent_chunk_has_no_language() -> None:
    silent = {**CHUNK, "text": "", "has_speech": False}
    del silent["language"]
    chunk = TranscriptChunk.model_validate(silent)
    assert (chunk.text, chunk.has_speech, chunk.language) == ("", False, None)


def test_unknown_fields_are_ignored() -> None:
    assert TranscriptChunk.model_validate({**CHUNK, "speaker": "A"}).seq == 3


@pytest.mark.parametrize(
    "field",
    ["stream_id", "capture_id", "seq", "stream_time_start", "text", "has_speech", "created_at"],
)
def test_required_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        TranscriptChunk.model_validate({k: v for k, v in CHUNK.items() if k != field})


def test_created_at_needs_a_timezone() -> None:
    with pytest.raises(ValidationError):
        TranscriptChunk.model_validate({**CHUNK, "created_at": "2026-12-08T21:00:00"})
