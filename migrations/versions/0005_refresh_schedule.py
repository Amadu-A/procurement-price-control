# migrations/versions/0005_refresh_schedule.py
"""Расписание получения прайса отдельной серии."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "supplier_sources",
        sa.Column("refresh_interval_hours", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("supplier_sources", sa.Column("next_refresh_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "ck_source_refresh_schedule",
        "supplier_sources",
        "(refresh_interval_hours = 0 AND next_refresh_at IS NULL) OR "
        "(refresh_interval_hours BETWEEN 1 AND 720 AND next_refresh_at IS NOT NULL AND enabled AND url IS NOT NULL)",
    )
    op.create_index(
        "ix_source_next_refresh",
        "supplier_sources",
        ["next_refresh_at"],
        postgresql_where=sa.text("next_refresh_at IS NOT NULL"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM supplier_sources WHERE refresh_interval_hours > 0)")
    ):
        raise RuntimeError("Перед откатом отключите расписания источников")
    op.drop_index("ix_source_next_refresh", table_name="supplier_sources")
    op.drop_constraint("ck_source_refresh_schedule", "supplier_sources", type_="check")
    op.drop_column("supplier_sources", "next_refresh_at")
    op.drop_column("supplier_sources", "refresh_interval_hours")
