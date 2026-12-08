# migrations/versions/0006_latest_offer_observation.py
"""Индекс последней основной строки прайса по предложению."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Обеспечивает выбор одной строки независимо от глубины истории цен."""
    op.create_index(
        "ix_items_latest_primary_offer",
        "price_list_items",
        ["offer_id", sa.text("id DESC")],
        postgresql_where=sa.text("is_primary AND price_list_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Удаляет индекс, сохраняя данные прайсов и предложений."""
    op.drop_index("ix_items_latest_primary_offer", table_name="price_list_items")
