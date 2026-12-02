"""新增 price_adjustments：除權息、減資與變更面額的參考價，用來計算 adj_close（spec v0.6）

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "price_adjustments",
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("ex_date", sa.Date(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("prev_close", sa.Double(), nullable=False),
        sa.Column("ref_price", sa.Double(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('ex_rights', 'capital_reduction', 'par_value_change')",
            name=op.f("ck_price_adjustments_kind"),
        ),
        sa.CheckConstraint(
            "prev_close > 0 AND ref_price > 0", name=op.f("ck_price_adjustments_positive_prices")
        ),
        sa.ForeignKeyConstraint(
            ["asset_id"], ["assets.id"], name=op.f("fk_price_adjustments_asset_id_assets")
        ),
        sa.PrimaryKeyConstraint("asset_id", "ex_date", "kind", name=op.f("pk_price_adjustments")),
    )


def downgrade() -> None:
    op.drop_table("price_adjustments")
