import uuid
from unittest.mock import patch

from stakeout_shared.db import async_database_url, uuid7


def test_async_database_url_swaps_driver() -> None:
    assert (
        async_database_url("postgresql://u:p@localhost:5432/db")
        == "postgresql+asyncpg://u:p@localhost:5432/db"
    )


def test_uuid7_is_version_7_and_time_ordered() -> None:
    ids = [uuid7() for _ in range(3)]
    assert all(i.version == 7 and i.variant == uuid.RFC_4122 for i in ids)
    with patch("stakeout_shared.db.time.time_ns", return_value=1_700_000_000_000 * 1_000_000):
        earlier = uuid7()
    assert earlier < ids[0]
    assert earlier.int >> 80 == 1_700_000_000_000
