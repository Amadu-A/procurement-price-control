# migrations/versions/0008_commercial_prices.py
"""Раздельные коммерческие цены и адресное задание для существующего предложения."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for field in ("retail_price", "wholesale_price"):
        op.add_column("offer_versions", sa.Column(field, sa.Numeric(24, 8)))
    op.add_column(
        "processing_jobs", sa.Column("offer_id", sa.Uuid(), sa.ForeignKey("supplier_offers.id"))
    )
    op.drop_constraint("ck_job_kind", "processing_jobs", type_="check")
    op.create_check_constraint(
        "ck_job_kind", "processing_jobs", "kind IN ('upload','refresh','offer_quote')"
    )
    op.create_check_constraint(
        "ck_job_offer", "processing_jobs", "(kind = 'offer_quote') = (offer_id IS NOT NULL)"
    )

    op.execute(
        "CREATE INDEX ix_items_products_offer ON price_list_items "
        "(offer_id, observed_at DESC, id DESC) WHERE is_primary AND original_payload ? 'products'"
    )


def downgrade() -> None:
    used = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM processing_jobs WHERE offer_id IS NOT NULL) OR EXISTS "
            "(SELECT 1 FROM offer_versions WHERE retail_price IS NOT NULL OR wholesale_price IS NOT NULL)"
        )
    )
    if used:
        raise RuntimeError("Откат потеряет зарегистрированные коммерческие цены или задания")
    op.drop_index("ix_items_products_offer", table_name="price_list_items")
    op.drop_constraint("ck_job_offer", "processing_jobs", type_="check")
    op.drop_constraint("ck_job_kind", "processing_jobs", type_="check")
    op.create_check_constraint("ck_job_kind", "processing_jobs", "kind IN ('upload','refresh')")
    op.drop_column("processing_jobs", "offer_id")
    for field in ("retail_price", "wholesale_price"):
        op.drop_column("offer_versions", field)
