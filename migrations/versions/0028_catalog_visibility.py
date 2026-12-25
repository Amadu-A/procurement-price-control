# migrations/versions/0028_catalog_visibility.py
"""Локальная частота обслуживания для индексного чтения глубоких страниц."""

from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # При стандартном пороге 20% почти все страницы успевают потерять
    # отметку видимости до очистки. У таблицы порядка 33 записей на страницу.
    op.execute("SET LOCAL lock_timeout='4s'")
    op.execute("""
        ALTER TABLE catalog_live SET (
            autovacuum_vacuum_scale_factor=0.005,
            autovacuum_vacuum_insert_scale_factor=0.01,
            autovacuum_analyze_scale_factor=0.01
        )
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout='4s'")
    op.execute("""
        ALTER TABLE catalog_live RESET (
            autovacuum_vacuum_scale_factor,
            autovacuum_vacuum_insert_scale_factor,
            autovacuum_analyze_scale_factor
        )
    """)
