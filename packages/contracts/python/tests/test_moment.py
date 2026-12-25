from stakeout_contracts import Moment


def test_an_unknown_field_parses() -> None:
    moment = Moment.model_validate(
        {
            "moment_id": "019b2a1e-0000-7000-8000-000000000000",
            "stream_id": "yt:4t4AQ15yj1M",
            "stream_time_start": 40.0,
            "stream_time_end": 55.5,
            "kind": "announcement",
            "title": "Big news",
            "created_at": "2026-12-16T10:00:00Z",
            "added_later": True,
        }
    )
    assert (moment.stream_time_end, moment.kind) == (55.5, "announcement")
