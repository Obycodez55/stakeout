"""Chunks the extension's own encoder made in Chrome, from a rising tone."""

import array
import math
from pathlib import Path

import pytest

from stakeout_api import opus

FIXTURES = Path(__file__).parent / "fixtures"


def _tone(i: int) -> int:
    seconds = i / 16000
    return round(8000 * math.sin(2 * math.pi * (200 * seconds + 60 * seconds**2)))


@pytest.mark.parametrize("samples", [320, 1234, 16000])
async def test_a_browsers_chunk_decodes_to_exactly_its_length(samples: int) -> None:
    data = (FIXTURES / f"browser-chunk-{samples}.opus").read_bytes()

    assert len(await opus.decode(data, samples)) == samples * 2


async def test_a_browsers_chunk_starts_where_the_sound_did() -> None:
    pcm = array.array(
        "h", await opus.decode((FIXTURES / "browser-chunk-16000.opus").read_bytes(), 16000)
    )

    def error(lag: int) -> int:
        return sum((pcm[i + lag] - _tone(i)) ** 2 for i in range(200, 8000))

    assert min(range(-20, 21), key=error) == 0
