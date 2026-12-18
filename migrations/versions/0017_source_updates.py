# migrations/versions/0017_source_updates.py
"""Граница наблюдений при смене изделия и чтение нескольких продавцов."""

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "ALTER TABLE supplier_offers ADD COLUMN identity_from_item bigint NOT NULL DEFAULT 0"
    )
    op.execute("ALTER TABLE discount_rule_scopes ADD COLUMN retired_at timestamptz")
    op.execute("""ALTER TABLE source_conflicts DROP CONSTRAINT source_conflicts_decision_check,
        ADD CONSTRAINT source_conflicts_decision_check CHECK(decision IS NULL OR decision IN
        ('same','different','expired','superseded','applied'))""")
    op.execute("""CREATE INDEX ix_active_product_sellers ON supplier_offers(product_id,supplier_id)
        WHERE is_available_in_source IS TRUE""")
    for table, fields in (
        ("supplier_offers", "product_id,supplier_id,is_available_in_source"),
        ("products", "archived_at"),
    ):
        op.execute(f"""CREATE TRIGGER invalidate_product_counts AFTER INSERT OR DELETE OR UPDATE OF {fields}
            ON {table} FOR EACH STATEMENT EXECUTE FUNCTION invalidate_catalog_cache()""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT FROM source_conflicts WHERE decision='applied')
         OR EXISTS(SELECT FROM supplier_offers WHERE identity_from_item>0)
         OR EXISTS(SELECT FROM discount_rule_scopes WHERE retired_at IS NOT NULL) THEN
          RAISE EXCEPTION 'Есть опубликованные замены. Исправляйте прямой миграцией';
      END IF;
    END $$""")
    for table in ("products", "supplier_offers"):
        op.execute(f"DROP TRIGGER invalidate_product_counts ON {table}")
    op.drop_index("ix_active_product_sellers", table_name="supplier_offers")
    op.execute("""ALTER TABLE source_conflicts DROP CONSTRAINT source_conflicts_decision_check,
        ADD CONSTRAINT source_conflicts_decision_check CHECK(decision IS NULL OR decision IN
        ('same','different','expired','superseded'))""")
    op.drop_column("discount_rule_scopes", "retired_at")
    op.drop_column("supplier_offers", "identity_from_item")
