# migrations/versions/0014_supplier_schedule.py
"""Разнести существующие публикации по ночным слотам, сохранив местный день."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op

from app.settings import Settings

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "supplier_sources",
        sa.Column("refresh_time", sa.String(5), nullable=False, server_default="03:00"),
    )
    op.add_column(
        "supplier_sources",
        sa.Column("refresh_weekday", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column("processing_jobs", sa.Column("retry_at", sa.DateTime(timezone=True)))
    conn = op.get_bind()
    zone = ZoneInfo(Settings().supplier_timezone)
    now = conn.scalar(sa.text("SELECT now()"))
    rows = conn.execute(
        sa.text("""
        SELECT s.id, s.next_refresh_at, s.refresh_interval_hours
        FROM supplier_sources s
        WHERE s.enabled AND s.refresh_interval_hours IN (24, 168)
        ORDER BY (SELECT max(p.size) FROM price_lists p WHERE p.source_id=s.id AND p.is_current)
            NULLS FIRST, s.id
        FOR UPDATE OF s
    """)
    ).all()
    # Сначала небольшие файлы. При большом числе прайсов уменьшаем шаг внутри 03–06.
    step = max(1, 180 // max(3, len(rows)))
    for index, row in enumerate(rows):
        day = row.next_refresh_at.astimezone(zone).date()
        hour, minute = divmod(180 + (index * step) % 180, 60)
        target = datetime.combine(day, time(hour, minute), zone)
        period = timedelta(hours=row.refresh_interval_hours)
        if target.astimezone(UTC) <= now:
            target += max(1, (now.astimezone(zone) - target) // period + 1) * period
        conn.execute(
            sa.text("""
            UPDATE supplier_sources SET refresh_time=:clock, refresh_weekday=:weekday,
                next_refresh_at=:target WHERE id=:id
        """),
            dict(
                clock=target.strftime("%H:%M"),
                weekday=day.weekday(),
                target=target.astimezone(UTC),
                id=row.id,
            ),
        )


def downgrade():
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM processing_jobs WHERE retry_at IS NOT NULL)")
    ):
        raise RuntimeError("Дождитесь отложенных повторов обновления")
    op.drop_column("processing_jobs", "retry_at")
    op.drop_column("supplier_sources", "refresh_weekday")
    op.drop_column("supplier_sources", "refresh_time")
