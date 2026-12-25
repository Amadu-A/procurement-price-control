# migrations/versions/0024_supplier_details.py
"""Подтверждённые описания из листов, отдельно от торговой версии и исходных наблюдений."""

from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE supplier_offers ADD COLUMN source_details jsonb")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT FROM supplier_offers WHERE source_details IS NOT NULL)
      THEN RAISE EXCEPTION 'Есть привязки к листам. Сначала выполните адресный откат'; END IF;
    END $$""")
    op.drop_column("supplier_offers", "source_details")
