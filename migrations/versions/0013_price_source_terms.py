# migrations/versions/0013_price_source_terms.py
"""Исходная валюта, курс, скидка и дата документа конкретной версии цены."""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE offer_versions ADD COLUMN source_terms jsonb")


def downgrade():
    op.execute("ALTER TABLE offer_versions DROP COLUMN source_terms")
