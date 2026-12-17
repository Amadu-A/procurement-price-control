# migrations/versions/0016_source_conflicts.py
"""Снимки спорных кодов и решения операторов, независимо от ротации файлов."""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE source_conflicts(
        id uuid PRIMARY KEY, source_id uuid NOT NULL REFERENCES supplier_sources(id),
        source_item_key text NOT NULL, price_list_id uuid NOT NULL REFERENCES price_lists(id),
        offer_id uuid REFERENCES supplier_offers(id), product_id uuid REFERENCES products(id),
        version_id uuid REFERENCES offer_versions(id), evidence jsonb NOT NULL,
        fingerprint text NOT NULL, revision uuid NOT NULL, decision text,
        actor text, decided_at timestamptz, selected_row integer,
        result_offer_id uuid REFERENCES supplier_offers(id),
        created_at timestamptz NOT NULL DEFAULT now(),
        CHECK(decision IS NULL OR decision IN ('same','different','expired','superseded')),
        CHECK((decision IS NULL) = (decided_at IS NULL))
    )""")
    op.execute("""CREATE UNIQUE INDEX uq_review_key ON source_conflicts(source_id,source_item_key)
                  WHERE decision IS NULL""")
    op.execute("CREATE INDEX ix_review_offer ON source_conflicts(offer_id)")
    op.execute("CREATE INDEX ix_review_price ON source_conflicts(price_list_id)")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT FROM source_conflicts) THEN
          RAISE EXCEPTION 'Есть сохранённые решения или спорные позиции. Откат схемы остановлен';
      END IF;
    END $$""")
    op.drop_table("source_conflicts")
