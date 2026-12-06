from stakeout_shared.db import async_database_url


def test_async_database_url_swaps_driver() -> None:
    assert (
        async_database_url("postgresql://u:p@localhost:5432/db")
        == "postgresql+asyncpg://u:p@localhost:5432/db"
    )
