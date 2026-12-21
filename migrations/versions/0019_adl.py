# migrations/versions/0019_adl.py
"""Версии отдельных публикаций АДЛ и локальный курс на дату расчёта."""

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE adl_publications (
        id uuid PRIMARY KEY, source_id uuid NOT NULL REFERENCES supplier_sources(id),
        job_id uuid NOT NULL REFERENCES processing_jobs(id), series text NOT NULL,
        item jsonb NOT NULL, sha256 varchar(64) NOT NULL, path text, records jsonb,
        received_at timestamptz NOT NULL, accepted_at timestamptz,
        is_current boolean NOT NULL DEFAULT false, created_at timestamptz NOT NULL DEFAULT now())""")
    op.execute(
        "CREATE UNIQUE INDEX uq_adl_active ON adl_publications(source_id,series) WHERE is_current"
    )
    op.execute("CREATE INDEX ix_adl_by_date ON adl_publications(source_id,series,accepted_at)")
    op.execute("""CREATE TABLE adl_eur_rates (
        day date PRIMARY KEY, rate jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now())""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT FROM adl_publications) OR EXISTS(SELECT FROM adl_eur_rates) THEN
          RAISE EXCEPTION 'Есть сохранённые данные АДЛ. Откат схемы остановлен';
      END IF;
    END $$""")
    op.drop_table("adl_eur_rates")
    op.drop_table("adl_publications")
