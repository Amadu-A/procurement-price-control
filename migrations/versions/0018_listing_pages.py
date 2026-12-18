# migrations/versions/0018_listing_pages.py
"""Согласованное сохранение страницы и позиции обхода сайта до приёмки прайса."""

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE listing_pages (
        job_id uuid NOT NULL REFERENCES processing_jobs(id) ON DELETE CASCADE,
        category text NOT NULL, number integer NOT NULL,
        checkpoint jsonb NOT NULL, records jsonb NOT NULL,
        PRIMARY KEY(job_id,category,number))""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT FROM listing_pages) THEN
          RAISE EXCEPTION 'Есть сохранённые страницы. Сначала завершите обход';
      END IF;
    END $$""")
    op.drop_table("listing_pages")
