"""quiet alerts

Revision ID: 338617249630
Revises: 119c64c08334
Create Date: 2026-12-26 16:44:23.338570
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "338617249630"
down_revision: str | None = "119c64c08334"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "alerts", sa.Column("quiet", sa.Boolean(), server_default=sa.text("false"), nullable=False)
    )


def downgrade() -> None:
    op.drop_column("alerts", "quiet")
