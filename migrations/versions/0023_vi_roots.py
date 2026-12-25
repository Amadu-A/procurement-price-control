# migrations/versions/0023_vi_roots.py
"""Дерево корневого плана и зафиксированная до его запуска выборка вне XML."""

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE vi_root_nodes (
        cycle_id uuid REFERENCES vi_cycles(id), node text, parent text, root text NOT NULL,
        term text NOT NULL, branch text, leaf boolean NOT NULL, direct_skus int NOT NULL,
        PRIMARY KEY (cycle_id,node))""")
    op.execute("""CREATE TABLE vi_root_baseline (
        cycle_id uuid REFERENCES vi_cycles(id), sku text, offer_id uuid NOT NULL,
        active boolean NOT NULL, confirmed boolean NOT NULL, checked_at timestamptz,
        logged boolean NOT NULL, PRIMARY KEY (cycle_id,sku))""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT FROM vi_root_nodes) OR EXISTS(SELECT FROM vi_root_baseline)
      THEN RAISE EXCEPTION 'Есть сохранённая сверка ВИ. Используйте адресный возврат плана'; END IF;
    END $$""")
    op.drop_table("vi_root_baseline")
    op.drop_table("vi_root_nodes")
