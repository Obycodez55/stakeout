from stakeout_contracts import Alert


def test_an_unknown_kind_and_field_parse() -> None:
    alert = Alert.model_validate(
        {
            "alert_id": "a",
            "user_id": "u",
            "stream_id": "yt:4t4AQ15yj1M",
            "kind": "lifecycle",
            "stream_time": 12.5,
            "created_at": "2026-12-16T10:00:00Z",
            "added_later": True,
        }
    )
    assert (alert.kind, alert.stream_time) == ("lifecycle", 12.5)


def test_a_message_without_quiet_is_one_that_notifies() -> None:
    alert = Alert(
        alert_id="a",
        user_id="u",
        stream_id="yt:x",
        kind="trigger",
        stream_time=1,
        created_at="2026-12-16T10:00:00Z",
    )
    assert alert.quiet is False
