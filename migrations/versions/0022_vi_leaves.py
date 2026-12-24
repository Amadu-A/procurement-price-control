# migrations/versions/0022_vi_leaves.py
"""План конечных категорий, происхождение страниц и восстановление старого плана."""

from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""ALTER TABLE vi_requests ADD term text, ADD position integer,
                   ADD wait_ms integer, ADD network_ms integer""")
    op.execute("""ALTER TABLE vi_cycles ADD previous_plan jsonb""")
    op.execute("""ALTER TABLE vi_queries ADD retired_by uuid, ADD bucket smallint,
                  ADD carried_pages integer NOT NULL DEFAULT 0""")
    op.execute("""ALTER TABLE vi_page_cache ADD signature text""")
    op.execute(
        """ALTER TABLE vi_results ADD signature text, ADD disputed boolean NOT NULL DEFAULT false"""
    )
    op.execute("""CREATE TABLE vi_leaves(
        cycle_id uuid REFERENCES vi_cycles(id), node text, parent text, path text[] NOT NULL,
        term text NOT NULL, direct_skus int NOT NULL,
        PRIMARY KEY(cycle_id,node))""")
    op.execute("CREATE INDEX ix_vi_leaf_term ON vi_leaves(cycle_id,term)")
    op.execute("""CREATE TABLE vi_pages(
        cycle_id uuid REFERENCES vi_cycles(id), term text, position integer, raw_count integer,
        origin text NOT NULL, observed timestamptz, digest text, skus text[], branches jsonb,
        conflicts jsonb, parse_ms integer, write_ms integer, service_ms integer,
        PRIMARY KEY(cycle_id,term,position))""")
    op.execute("""CREATE TABLE vi_confirmation_changes(
        cycle_id uuid REFERENCES vi_cycles(id), offer_id uuid, previous jsonb NOT NULL,
        changed_at timestamptz NOT NULL, restored_at timestamptz, PRIMARY KEY(cycle_id,offer_id))""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT FROM vi_leaves) OR EXISTS(SELECT FROM vi_confirmation_changes)
      THEN RAISE EXCEPTION 'Есть сохранённые планы ВИ. Используйте адресный откат'; END IF;
    END $$""")
    for name in ("vi_confirmation_changes", "vi_pages", "vi_leaves"):
        op.drop_table(name)
    op.execute("ALTER TABLE vi_results DROP signature, DROP disputed")
    op.execute("ALTER TABLE vi_page_cache DROP signature")
    op.execute("ALTER TABLE vi_queries DROP retired_by, DROP bucket, DROP carried_pages")
    op.execute("ALTER TABLE vi_cycles DROP previous_plan")
    op.execute("ALTER TABLE vi_requests DROP term, DROP position, DROP wait_ms, DROP network_ms")
