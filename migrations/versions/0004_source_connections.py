# migrations/versions/0004_source_connections.py
"""Раздельное хранение состояния интернет-подключения и учётных данных."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "supplier_sources",
        sa.Column("auth_required", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("supplier_sources", sa.Column("auth_credentials_encrypted", sa.Text()))
    op.add_column(
        "supplier_sources", sa.Column("connection_checked_at", sa.DateTime(timezone=True))
    )
    op.add_column("supplier_sources", sa.Column("connection_http_status", sa.Integer()))
    op.add_column("supplier_sources", sa.Column("connection_ok", sa.Boolean()))
    op.add_column("supplier_sources", sa.Column("connection_error", sa.Text()))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM supplier_sources WHERE auth_required)")
    ):
        raise RuntimeError("Перед откатом необходимо сохранить настройки авторизации поставщиков")
    for name in (
        "connection_error",
        "connection_ok",
        "connection_http_status",
        "connection_checked_at",
        "auth_credentials_encrypted",
        "auth_required",
    ):
        op.drop_column("supplier_sources", name)
