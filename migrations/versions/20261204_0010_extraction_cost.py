"""extractions 加上 cost_usd：Claude API 月預算（spec v0.21）

之前的列沒有分開記快取讀取的 token，用 2026-12-04 從批次結果量到的比例估算：每次呼叫
約 120 個未快取的輸入 token，其餘都是快取讀取。那時只用過 Haiku 5.5；第一批 Message Batch
（04:26:45 UTC）以前是即時呼叫，之後是批次（半價）。

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("extractions") as batch_op:
        batch_op.add_column(sa.Column("cost_usd", sa.Double(), nullable=True))
    # Haiku 5.5 每百萬 token：輸入 0.10、快取讀取 0.01、輸出 0.50 美元
    op.execute(
        """
        UPDATE extractions SET cost_usd =
            (max(input_tokens - 120, 0) * 0.01 + min(input_tokens, 120) * 0.10
             + output_tokens * 0.50) / 1e6
            * (CASE WHEN created_at < '2026-12-04 04:26:45' THEN 1.0 ELSE 0.5 END)
        WHERE input_tokens IS NOT NULL AND model = 'claude-haiku-5-5'
        """
    )


def downgrade() -> None:
    with op.batch_alter_table("extractions") as batch_op:
        batch_op.drop_column("cost_usd")
