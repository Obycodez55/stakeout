from stakeout_contracts import HypePoint


def test_an_unknown_field_parses() -> None:
    point = HypePoint.model_validate(
        {
            "stream_id": "yt:4t4AQ15yj1M",
            "window_start": 40,
            "window_end": 50,
            "score": 81,
            "created_at": "2026-12-16T10:00:00Z",
            "added_later": True,
        }
    )
    assert (point.window_start, point.score) == (40, 81)
