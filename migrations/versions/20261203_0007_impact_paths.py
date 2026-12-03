"""影響映射：impact_paths，impacts 加上版本唯一索引（spec v0.16）

impact_paths：每個 impact 的各條路徑（圖譜邊或因子曝險）與貢獻，回測依關係類型分組用。
和 impacts 一樣只新增不修改，由觸發器強制。

impacts 只加唯一索引，不重建表，原本的觸發器不受影響。

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "impact_paths"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("impact_id", sa.Integer(), nullable=False),
        sa.Column("relation_type", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("relation_id", sa.Integer(), nullable=True),
        sa.Column("exposure_id", sa.Integer(), nullable=True),
        sa.Column("contribution", sa.Double(), nullable=False),
        sa.Column("path_explain", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "relation_type IN ('self', 'supplier', 'customer', 'competitor', 'price_peer', "
            "'theme', 'industry', 'factor')",
            name=op.f("ck_impact_paths_relation_type"),
        ),
        sa.ForeignKeyConstraint(
            ["exposure_id"],
            ["factor_exposures.id"],
            name=op.f("fk_impact_paths_exposure_id_factor_exposures"),
        ),
        sa.ForeignKeyConstraint(
            ["impact_id"], ["impacts.id"], name=op.f("fk_impact_paths_impact_id_impacts")
        ),
        sa.ForeignKeyConstraint(
            ["relation_id"], ["relations.id"], name=op.f("fk_impact_paths_relation_id_relations")
        ),
        sa.ForeignKeyConstraint(
            ["source_id"], ["entities.id"], name=op.f("fk_impact_paths_source_id_entities")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_impact_paths")),
    )
    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.create_index(batch_op.f("ix_impact_paths_impact_id"), ["impact_id"], unique=False)
    for op_name in ("UPDATE", "DELETE"):
        op.execute(
            f"CREATE TRIGGER {TABLE}_no_{op_name.lower()} BEFORE {op_name} ON {TABLE} "
            f"BEGIN SELECT RAISE(ABORT, 'append-only: {TABLE} 只能新增，不能 {op_name}'); END"
        )

    op.create_index(
        "uq_impacts_version",
        "impacts",
        ["event_id", "asset_id", "model_version", "horizon"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_impacts_version", table_name="impacts")
    for op_name in ("update", "delete"):
        op.execute(f"DROP TRIGGER {TABLE}_no_{op_name}")
    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.drop_index(batch_op.f("ix_impact_paths_impact_id"))
    op.drop_table(TABLE)
