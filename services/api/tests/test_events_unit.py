import pytest

from stakeout_api.events import resume_start

NOW = 1_800_000_000_000
MINUTE = 60_000


@pytest.mark.parametrize(
    ("last_event_id", "start"),
    [
        (f"{NOW}-3", str(NOW - 5000)),
        (str(NOW - 10 * MINUTE), str(NOW - 10 * MINUTE - 5000)),
        (f"{NOW - 10 * MINUTE - 1}-0", None),
        (f"{NOW + 2 * MINUTE}-0", None),
        ("", None),
        ("$", None),
        (f"{NOW}-0-1", None),
        ("9" * 40, None),
    ],
)
def test_where_a_resume_starts(last_event_id: str, start: str | None) -> None:
    assert resume_start(last_event_id, NOW) == start
