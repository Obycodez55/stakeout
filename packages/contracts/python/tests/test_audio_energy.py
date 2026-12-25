import pytest
from pydantic import ValidationError

from stakeout_contracts import AudioEnergy

ENERGY = {
    "stream_id": "yt:4t4AQ15yj1M",
    "capture_id": "cap-1",
    "seq": 3,
    "stream_time_start": 15.0,
    "rms_db": [-40.0, -38.5, -90.0, -20.1, -22.0],
    "peak_db": -6.2,
    "created_at": "2026-12-08T21:00:00Z",
}


def test_energy_parses_per_second_values_and_the_peak() -> None:
    energy = AudioEnergy.model_validate(ENERGY)
    assert (energy.seq, energy.rms_db, energy.peak_db) == (3, ENERGY["rms_db"], -6.2)


def test_a_short_last_chunk_carries_fewer_values() -> None:
    assert len(AudioEnergy.model_validate({**ENERGY, "rms_db": [-30.0, -31.0]}).rms_db) == 2


def test_unknown_fields_are_ignored() -> None:
    assert AudioEnergy.model_validate({**ENERGY, "lufs": -14.0}).seq == 3


@pytest.mark.parametrize(
    "field",
    ["stream_id", "capture_id", "seq", "stream_time_start", "rms_db", "peak_db", "created_at"],
)
def test_required_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        AudioEnergy.model_validate({k: v for k, v in ENERGY.items() if k != field})


def test_seq_cannot_be_negative() -> None:
    with pytest.raises(ValidationError):
        AudioEnergy.model_validate({**ENERGY, "seq": -1})
