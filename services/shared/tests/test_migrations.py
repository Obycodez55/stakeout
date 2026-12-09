import pytest
from alembic import command
from alembic.config import Config

pytestmark = pytest.mark.integration


def test_migrations_at_head_match_the_models(alembic_config: Config) -> None:
    command.check(alembic_config)
