# migrations/versions/0003_processing_versions.py
"""Разделение исторических версий обработки и исходных файлов."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint("uq_price_lists_job", "price_lists", ["job_id"])
    op.create_index("ix_price_lists_source_sha", "price_lists", ["source_id", "sha256"])
    op.drop_constraint("price_lists_source_id_sha256_key", "price_lists", type_="unique")


def downgrade() -> None:
    connection = op.get_bind()
    repeated = connection.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM price_lists GROUP BY source_id, sha256 HAVING count(*) > 1)"
        )
    )
    if repeated:
        raise RuntimeError(
            "Откат невозможен без потери истории: существуют результаты разных обработок одного файла"
        )
    op.create_unique_constraint(
        "price_lists_source_id_sha256_key", "price_lists", ["source_id", "sha256"]
    )
    op.drop_index("ix_price_lists_source_sha", table_name="price_lists")
    op.drop_constraint("uq_price_lists_job", "price_lists", type_="unique")
