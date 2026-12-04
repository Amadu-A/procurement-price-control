# migrations/versions/0002_price_provenance.py
"""Отдельные время принятия и URL валидатора при сохранении происхождения файла."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("price_lists", sa.Column("accepted_at", sa.DateTime(timezone=True)))
    op.add_column("price_lists", sa.Column("validator_url", sa.Text()))
    op.execute(
        """
        UPDATE price_lists p
        SET accepted_at = COALESCE(j.finished_at, p.created_at),
            validator_url = CASE WHEN p.origin = 'website' THEN p.source_url ELSE NULL END
        FROM processing_jobs j
        WHERE p.job_id = j.id
        """
    )
    op.alter_column(
        "price_lists",
        "accepted_at",
        nullable=False,
        server_default=sa.func.clock_timestamp(),
    )


def downgrade() -> None:
    op.drop_column("price_lists", "validator_url")
    op.drop_column("price_lists", "accepted_at")
