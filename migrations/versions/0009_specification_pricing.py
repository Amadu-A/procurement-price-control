# migrations/versions/0009_specification_pricing.py
"""Спецификации, фоновые задания и журнал изменений поискового индекса."""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "ALTER TABLE processing_jobs ALTER COLUMN source_id DROP NOT NULL, ADD COLUMN parameters jsonb NOT NULL DEFAULT '{}', DROP CONSTRAINT ck_job_kind, DROP CONSTRAINT ck_job_status"
    )
    op.execute("""ALTER TABLE processing_jobs ADD CONSTRAINT ck_job_kind CHECK (
        (kind IN ('upload','refresh','offer_quote') AND source_id IS NOT NULL) OR
        (kind IN ('spec_pricing','product_index') AND source_id IS NULL)),
        ADD CONSTRAINT ck_job_status CHECK (status IN ('queued','running','succeeded','failed','cancelled'))""")
    op.execute(
        "CREATE UNIQUE INDEX uq_active_product_index ON processing_jobs(kind) WHERE kind='product_index' AND status IN ('queued','running')"
    )
    op.execute("""CREATE FUNCTION spec_article(value text) RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
        SELECT lower(btrim(regexp_replace(normalize(value,NFKC),'[[:space:]]+',' ','g'))) $$""")
    for table, col in (
        ("products", "mpn"),
        ("supplier_offers", "mpn_raw"),
        ("supplier_offers", "supplier_article"),
    ):
        op.execute(
            f"CREATE INDEX ix_spec_{col} ON {table}(spec_article({col})) WHERE {col} IS NOT NULL"
        )
    op.execute("""CREATE TABLE product_index_changes (
        product_id uuid PRIMARY KEY, changed_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
    op.execute("""CREATE FUNCTION record_product_index_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
        IF TG_TABLE_NAME='products' THEN
          INSERT INTO product_index_changes VALUES (COALESCE(NEW.id,OLD.id),clock_timestamp())
          ON CONFLICT(product_id) DO UPDATE SET changed_at=excluded.changed_at;
        ELSE
          IF TG_OP <> 'INSERT' THEN
            INSERT INTO product_index_changes VALUES (OLD.product_id,clock_timestamp())
            ON CONFLICT(product_id) DO UPDATE SET changed_at=excluded.changed_at;
          END IF;
          IF TG_OP='INSERT' OR (TG_OP='UPDATE' AND NEW.product_id IS DISTINCT FROM OLD.product_id) THEN
            INSERT INTO product_index_changes VALUES (NEW.product_id,clock_timestamp())
            ON CONFLICT(product_id) DO UPDATE SET changed_at=excluded.changed_at;
          END IF;
        END IF;
        RETURN NULL;
        END $$""")
    for table, cols in (
        ("products", ("name", "mpn", "manufacturer_id", "attributes", "archived_at")),
        (
            "supplier_offers",
            (
                "product_id",
                "original_name",
                "original_manufacturer",
                "original_brand",
                "supplier_article",
                "mpn_raw",
                "is_available_in_source",
            ),
        ),
    ):
        op.execute(
            f"CREATE TRIGGER ix_change_insert_delete AFTER INSERT OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION record_product_index_change()"
        )
        check = " OR ".join(f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in cols)
        op.execute(
            f"CREATE TRIGGER ix_change_update AFTER UPDATE OF {','.join(cols)} ON {table} FOR EACH ROW WHEN ({check}) EXECUTE FUNCTION record_product_index_change()"
        )


def downgrade():
    # Результаты заданий потребовали бы потери данных при возврате исходного ограничения.
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM processing_jobs WHERE source_id IS NULL)
       THEN RAISE EXCEPTION 'Существуют задания спецификаций или индексации'; END IF; END $$""")
    for t in ("products", "supplier_offers"):
        for trigger in ("ix_change_insert_delete", "ix_change_update"):
            op.execute(f"DROP TRIGGER {trigger} ON {t}")
    op.execute("DROP FUNCTION record_product_index_change()")
    op.execute("DROP TABLE product_index_changes")
    for col in ("mpn", "mpn_raw", "supplier_article"):
        op.execute(f"DROP INDEX ix_spec_{col}")
    op.execute("DROP FUNCTION spec_article(text)")
    op.execute("DROP INDEX uq_active_product_index")
    op.execute("""ALTER TABLE processing_jobs DROP CONSTRAINT ck_job_kind,DROP CONSTRAINT ck_job_status,
        ALTER COLUMN source_id SET NOT NULL, DROP COLUMN parameters,
        ADD CONSTRAINT ck_job_kind CHECK(kind IN ('upload','refresh','offer_quote')),
        ADD CONSTRAINT ck_job_status CHECK(status IN ('queued','running','succeeded','failed'))""")
