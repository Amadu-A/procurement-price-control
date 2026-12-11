# migrations/versions/0011_catalog_reads.py
"""Индексы чтения активного каталога и согласование кэша справочников между процессами."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

FIELDS = "source_item_key,supplier_article,mpn_raw,original_name,original_brand,ens_number,jde_number,sku"
INDEXES = {
    "ix_products_active_name_id": "ON products(name,id) WHERE archived_at IS NULL",
    "ix_offers_active_supplier_product": "ON supplier_offers(supplier_id,product_id) WHERE is_available_in_source IS TRUE",
    "ix_offers_active_source_product": "ON supplier_offers(source_id,product_id) WHERE is_available_in_source IS TRUE",
    "ix_catalog_mpn_trgm": "ON products USING gin(mpn gin_trgm_ops) WHERE archived_at IS NULL AND mpn IS NOT NULL",
    "ix_catalog_offer_text_trgm": f"ON supplier_offers USING gin(catalog_offer_text({FIELDS}) gin_trgm_ops) WHERE is_available_in_source IS TRUE",
}
SIGNATURE = "catalog_offer_text(" + ",".join(["text"] * 8) + ")"
WATCH = {
    "suppliers": "INSERT OR UPDATE OR DELETE",
    "supplier_sources": "INSERT OR UPDATE OF name,supplier_id,kind,url,enabled OR DELETE",
    "manufacturers": "INSERT OR UPDATE OR DELETE",
    "price_lists": "INSERT OR UPDATE OF accepted_at,path OR DELETE",
}


def upgrade():
    body = " || chr(31) || ".join(f"coalesce(${i},'')" for i in range(1, 9))
    op.execute(
        f"CREATE OR REPLACE FUNCTION {SIGNATURE} RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT {body} $$"
    )
    op.execute(
        "CREATE TABLE IF NOT EXISTS catalog_cache_revision (singleton boolean PRIMARY KEY CHECK(singleton), revision bigint NOT NULL)"
    )
    op.execute("INSERT INTO catalog_cache_revision VALUES(true,0) ON CONFLICT DO NOTHING")
    op.execute("""CREATE OR REPLACE FUNCTION invalidate_catalog_cache() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN UPDATE catalog_cache_revision SET revision=revision+1 WHERE singleton; RETURN NULL; END $$""")
    for table, events in WATCH.items():
        op.execute(
            f"CREATE OR REPLACE TRIGGER invalidate_catalog_cache AFTER {events} ON {table} FOR EACH STATEMENT EXECUTE FUNCTION invalidate_catalog_cache()"
        )
    with op.get_context().autocommit_block():
        for name, ddl in INDEXES.items():
            valid = op.get_bind().scalar(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"),
                {"name": name},
            )
            if valid is False:
                op.execute(f"DROP INDEX CONCURRENTLY {name}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} {ddl}")


def downgrade():
    with op.get_context().autocommit_block():
        for name in reversed(INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    for table in WATCH:
        op.execute(f"DROP TRIGGER IF EXISTS invalidate_catalog_cache ON {table}")
    op.execute("DROP FUNCTION invalidate_catalog_cache()")
    op.execute("DROP TABLE catalog_cache_revision")
    op.execute(f"DROP FUNCTION {SIGNATURE}")
