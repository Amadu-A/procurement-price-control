# migrations/versions/0025_vi_adaptive.py
"""Разделяем потоки выдачи и связываем SKU с одним узлом контрольного дерева."""

from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("vi_page_cache", "vi_pages", "vi_requests", "vi_queries"):
        op.execute(f"""ALTER TABLE {table} ADD direction text NOT NULL DEFAULT 'unknown'
                    CHECK(direction IN ('unknown','asc','desc'))""")
        if table != "vi_page_cache":
            op.execute(f"ALTER TABLE {table} ADD signature text")
        ref = "plan_id" if table == "vi_queries" else "cycle_id"
        match = {
            "vi_page_cache": "AND p.signature=c.stats->>'signature'",
            "vi_pages": "AND p.skus IS NOT NULL AND p.origin<>'legacy'",
            "vi_requests": "AND p.method='products' AND p.term IS NOT NULL",
        }.get(table, "")
        op.execute(f"""UPDATE {table} p SET direction='asc',signature=c.stats->>'signature'
        FROM vi_cycles c WHERE c.id=p.{ref} AND c.stats->>'version' IN ('leaves/1','roots/1')
         AND c.stats->>'signature'=concat(c.stats->>'version',':',c.stats->>'region',':',
            c.stats->>'page_size',':','asc',':','price') {match}""")
        if table in ("vi_page_cache", "vi_pages"):
            op.execute(f"""ALTER TABLE {table} DROP CONSTRAINT {table}_pkey,
                ALTER signature SET DEFAULT 'unknown'""")
            op.execute(f"UPDATE {table} SET signature='unknown' WHERE signature IS NULL")
            op.execute(f"""ALTER TABLE {table} ADD PRIMARY KEY
                          (cycle_id,term,direction,signature,position)""")
    op.execute("""CREATE TABLE vi_branches (
        cycle_id uuid REFERENCES vi_cycles(id), node text, parent text, term text NOT NULL,
        path text[] NOT NULL, direct_skus int NOT NULL, subtree int NOT NULL,
        state text NOT NULL DEFAULT 'waiting', reason text, metrics jsonb NOT NULL DEFAULT '{}',
        PRIMARY KEY (cycle_id,node))""")
    op.execute("""CREATE TABLE vi_probes (
        cycle_id uuid REFERENCES vi_cycles(id),term text,direction text,signature text,
        position int, http int NOT NULL, observed timestamptz NOT NULL,skus text[] NOT NULL,
        PRIMARY KEY (cycle_id,term,direction,signature,position))""")
    op.execute("""CREATE TABLE vi_scope (
        cycle_id uuid REFERENCES vi_cycles(id),sku text,node text,
        xml boolean NOT NULL, active boolean NOT NULL,
        PRIMARY KEY(cycle_id,sku))""")
    op.execute("""CREATE INDEX ix_vi_scope_node ON vi_scope(cycle_id,node)""")
    op.execute("""CREATE INDEX ix_vi_request_cycle ON vi_requests(cycle_id,term,direction)""")
    op.execute("""CREATE UNIQUE INDEX uq_vi_adaptive_term
        ON vi_queries(plan_id,term,direction,signature) WHERE origin='adaptive'""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT FROM vi_branches) OR EXISTS(SELECT FROM vi_pages WHERE direction='desc')
        OR EXISTS(SELECT FROM vi_page_cache WHERE direction='desc')
      THEN RAISE EXCEPTION 'Есть разнонаправленные данные ВИ. Используйте возврат плана'; END IF;
    END $$""")
    op.drop_index("uq_vi_adaptive_term")
    op.drop_index("ix_vi_request_cycle")
    op.drop_table("vi_probes")
    op.drop_table("vi_scope")
    op.drop_table("vi_branches")
    for table in ("vi_page_cache", "vi_pages", "vi_requests", "vi_queries"):
        if table in ("vi_page_cache", "vi_pages"):
            op.execute(f"""ALTER TABLE {table} DROP CONSTRAINT {table}_pkey,
                          ADD PRIMARY KEY(cycle_id,term,position)""")
        op.execute(f"ALTER TABLE {table} DROP COLUMN direction")
        if table != "vi_page_cache":
            op.execute(f"ALTER TABLE {table} DROP COLUMN signature")
        else:
            op.execute(
                "ALTER TABLE vi_page_cache ALTER signature DROP NOT NULL, ALTER signature DROP DEFAULT"
            )
            op.execute("UPDATE vi_page_cache SET signature=NULL WHERE signature='unknown'")
