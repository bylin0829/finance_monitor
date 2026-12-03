"""relations 新增 evidence_from 與 role（spec v0.14）

evidence_from：公開資料最早可查到這條關係的日期；valid_from 仍是系統得知的日期。
role：path_explain 括號裡的簡短說明。兩欄都要加進「不能改的欄位」，所以重建觸發器。

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 0001 的 RELATIONS_LOCKED_COLUMNS 加上這次的兩欄；之後再加欄位要再重建一次
BASE_COLUMNS = (
    "id",
    "from_id",
    "to_id",
    "relation_type",
    "direction",
    "weight",
    "exposure",
    "source_note",
    "verified_at",
    "valid_from",
    "created_at",
)
NEW_COLUMNS = ("evidence_from", "role")


def _create_trigger(columns: tuple[str, ...]) -> None:
    changed = " OR ".join(f"NEW.{c} IS NOT OLD.{c}" for c in columns)
    op.execute(
        "CREATE TRIGGER relations_only_close_valid_to BEFORE UPDATE ON relations "
        f"WHEN OLD.valid_to IS NOT NULL OR NEW.valid_to IS NULL OR {changed} "
        "BEGIN SELECT RAISE(ABORT, "
        "'append-only: relations 只能把 valid_to 從空值填上，其他修改請新增一筆'); END"
    )


def upgrade() -> None:
    op.add_column("relations", sa.Column("evidence_from", sa.Date(), nullable=True))
    op.add_column("relations", sa.Column("role", sa.Text(), nullable=True))
    op.execute("DROP TRIGGER relations_only_close_valid_to")
    _create_trigger(BASE_COLUMNS + NEW_COLUMNS)


def downgrade() -> None:
    op.execute("DROP TRIGGER relations_only_close_valid_to")
    # SQLite 刪欄位要重建表，重建後 relations_no_delete 也要裝回
    op.execute("DROP TRIGGER relations_no_delete")
    with op.batch_alter_table("relations") as batch_op:
        batch_op.drop_column("role")
        batch_op.drop_column("evidence_from")
    op.execute(
        "CREATE TRIGGER relations_no_delete BEFORE DELETE ON relations "
        "BEGIN SELECT RAISE(ABORT, 'append-only: relations 不能刪除，請填 valid_to 關閉舊邊'); END"
    )
    _create_trigger(BASE_COLUMNS)
