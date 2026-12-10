# migrations/versions/0010_catalog_characteristics.py
"""Изолирует метаданные характеристик от текста векторного индекса."""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def trigger(metadata: bool):
    cols = ("name", "mpn", "manufacturer_id", "attributes", "archived_at")
    comparisons = []
    for col in cols:
        suffix = (
            " - ARRAY['characteristics','characteristic_provenance']"
            if metadata and col == "attributes"
            else ""
        )
        comparisons.append(f"(NEW.{col}{suffix}) IS DISTINCT FROM (OLD.{col}{suffix})")
    op.execute("DROP TRIGGER ix_change_update ON products")
    op.execute(
        f"CREATE TRIGGER ix_change_update AFTER UPDATE OF {','.join(cols)} ON products FOR EACH ROW WHEN ({' OR '.join(comparisons)}) EXECUTE FUNCTION record_product_index_change()"
    )


def upgrade():
    trigger(True)


def downgrade():
    trigger(False)
