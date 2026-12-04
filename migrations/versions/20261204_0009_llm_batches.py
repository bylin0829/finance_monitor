"""回補新聞用 Message Batches 抽取：llm_batches、pipeline_cursors（spec v0.20）

llm_batches 記錄送出的批次與裡面的新聞；pipeline_cursors 記錄依時間先後建事件做到哪裡。
都不是只新增的表，不需要觸發器。

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from finance_monitor.db.types import UTCDateTime

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NOW = sa.text("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))")


def upgrade() -> None:
    op.create_table(
        "llm_batches",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("prompt_version", sa.Text(), nullable=False),
        sa.Column("article_ids", sa.JSON(), nullable=False),
        sa.Column("submitted_at", UTCDateTime(), server_default=NOW, nullable=False),
        sa.Column("collected_at", UTCDateTime(), nullable=True),
        sa.Column("succeeded", sa.Integer(), nullable=True),
        sa.Column("failed", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_llm_batches")),
    )
    op.create_table(
        "pipeline_cursors",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("first_seen_at", UTCDateTime(), nullable=False),
        sa.Column("article_id", sa.Integer(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), server_default=NOW, nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_pipeline_cursors")),
    )


def downgrade() -> None:
    op.drop_table("pipeline_cursors")
    op.drop_table("llm_batches")
