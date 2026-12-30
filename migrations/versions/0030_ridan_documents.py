# migrations/versions/0030_ridan_documents.py
"""Свидетельства Ридан, в том числе без кода замены или действующего предложения."""

from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='4s'")
    op.execute("""
        CREATE TABLE ridan_documents (
          price_list_id uuid NOT NULL REFERENCES price_lists(id),
          series text NOT NULL,
          evidence jsonb NOT NULL,
          PRIMARY KEY (price_list_id, series)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE ridan_documents")
