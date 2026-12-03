"""新增 index_weights；刪除用舊算法估的 baseline 係數（spec v0.13）

異常報酬改用「扣除該股本身的大盤」，model = baseline 的係數要重估。舊係數是 2026-12-03 當天
估的，還沒有被任何判斷或回測用過，使用者同意一次性刪除（spec「已決定事項」2026-12-03）。
factor_exposures 只能新增，刪除前暫時拿掉觸發器，刪完立刻裝回。baseline_raw 不受影響。

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "factor_exposures"


def upgrade() -> None:
    op.create_table(
        "index_weights",
        sa.Column("index_id", sa.Text(), nullable=False),
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("weight", sa.Double(), nullable=False),
        sa.CheckConstraint(
            "weight >= 0 AND weight <= 1", name=op.f("ck_index_weights_weight_range")
        ),
        sa.ForeignKeyConstraint(
            ["asset_id"], ["assets.id"], name=op.f("fk_index_weights_asset_id_assets")
        ),
        sa.ForeignKeyConstraint(
            ["index_id"], ["assets.id"], name=op.f("fk_index_weights_index_id_assets")
        ),
        sa.PrimaryKeyConstraint("index_id", "asset_id", "date", name=op.f("pk_index_weights")),
    )

    op.execute(f"DROP TRIGGER {TABLE}_no_delete")
    op.execute(f"DELETE FROM {TABLE} WHERE model = 'baseline'")
    op.execute(
        f"CREATE TRIGGER {TABLE}_no_delete BEFORE DELETE ON {TABLE} "
        f"BEGIN SELECT RAISE(ABORT, 'append-only: {TABLE} 只能新增，不能 DELETE'); END"
    )


def downgrade() -> None:
    # 刪掉的係數無法還原；重跑 finance-monitor exposures 會用當時的算法重估
    op.drop_table("index_weights")
