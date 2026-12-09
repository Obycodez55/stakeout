"""summaries capture id key

Revision ID: 33a1eebcf37a
Revises: aa7e5bf3a921
Create Date: 2026-12-09 08:04:58.654456
"""

from collections.abc import Sequence

from alembic import op

revision: str = "33a1eebcf37a"
down_revision: str | None = "aa7e5bf3a921"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        op.f("uq_summaries_stream_id_level_range_start"), "summaries", type_="unique"
    )
    op.create_unique_constraint(
        op.f("uq_summaries_stream_id_capture_id_level_range_start"),
        "summaries",
        ["stream_id", "capture_id", "level", "range_start"],
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("uq_summaries_stream_id_capture_id_level_range_start"), "summaries", type_="unique"
    )
    op.create_unique_constraint(
        op.f("uq_summaries_stream_id_level_range_start"),
        "summaries",
        ["stream_id", "level", "range_start"],
    )
