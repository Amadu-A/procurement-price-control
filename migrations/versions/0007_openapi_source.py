# migrations/versions/0007_openapi_source.py
"""Разрешает отдельный тип источника для официального API."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_source_kind", "supplier_sources", type_="check")
    op.create_check_constraint(
        "ck_source_kind", "supplier_sources", "kind IN ('xlsx', 'web', 'openapi')"
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM supplier_sources WHERE kind='openapi')")
    ):
        raise RuntimeError("Откат невозможен, пока используется источник OpenAPI")
    op.drop_constraint("ck_source_kind", "supplier_sources", type_="check")
    op.create_check_constraint("ck_source_kind", "supplier_sources", "kind IN ('xlsx', 'web')")
