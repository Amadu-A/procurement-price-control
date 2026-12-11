# migrations/versions/0012_catalog_enrichment.py
"""Арендуемые пакеты извлечения и устойчивый технический источник предложения."""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def constraints(new):
    op.execute(
        "ALTER TABLE processing_jobs DROP CONSTRAINT ck_job_kind, DROP CONSTRAINT ck_job_status"
    )
    kinds = "'spec_pricing','product_index'" + (",'catalog_enrich'" if new else "")
    paused = " OR (kind='catalog_enrich' AND status='paused')" if new else ""
    op.execute(f"""ALTER TABLE processing_jobs ADD CONSTRAINT ck_job_kind CHECK (
        (kind IN ('upload','refresh','offer_quote') AND source_id IS NOT NULL) OR
        (kind IN ({kinds}) AND source_id IS NULL)),
        ADD CONSTRAINT ck_job_status CHECK (status IN ('queued','running','succeeded','failed','cancelled'){paused})""")


def upgrade():
    constraints(True)
    op.execute("ALTER TABLE supplier_offers ADD COLUMN characteristic_extraction jsonb")
    op.execute("""CREATE TABLE catalog_enrichment_items (
       job_id uuid NOT NULL REFERENCES processing_jobs(id), product_id uuid NOT NULL REFERENCES products(id),
       status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','enriched','empty','skipped','failed')),
       attempts integer NOT NULL DEFAULT 0, reason text, partial jsonb, PRIMARY KEY(job_id,product_id))""")
    op.execute(
        "CREATE UNIQUE INDEX uq_enrichment_pending_product ON catalog_enrichment_items(product_id) WHERE status='pending'"
    )
    op.execute(
        "CREATE INDEX ix_enrichment_batch ON catalog_enrichment_items(job_id,attempts DESC,product_id) WHERE status='pending'"
    )
    op.execute("""CREATE UNIQUE INDEX uq_enrichment_active_mode ON processing_jobs((parameters->>'mode'))
        WHERE kind='catalog_enrich' AND status IN ('queued','running','paused')""")
    op.execute(
        "CREATE UNIQUE INDEX uq_enrichment_running ON processing_jobs(kind) WHERE kind='catalog_enrich' AND status='running'"
    )


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM processing_jobs WHERE kind='catalog_enrich')
        OR EXISTS(SELECT 1 FROM supplier_offers WHERE characteristic_extraction IS NOT NULL)
        THEN RAISE EXCEPTION 'Есть сохранённые результаты или задания обогащения'; END IF; END $$""")
    op.execute("DROP INDEX uq_enrichment_running, uq_enrichment_active_mode")
    op.execute("DROP TABLE catalog_enrichment_items")
    op.execute("ALTER TABLE supplier_offers DROP COLUMN characteristic_extraction")
    constraints(False)
