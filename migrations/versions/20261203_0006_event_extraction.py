"""事件抽取：extractions、event_entities，articles 新增 summary 與 embedding（spec v0.15）

extractions：每則新聞的抽取紀錄（LLM 原始輸出、狀態、歸入的事件）。
event_entities：事件的主角、相關實體與主題（含主題方向）。
articles.summary：RSS 摘要；articles.embedding：標題的文字向量，事件聚類用。

articles 只加欄位，SQLite 用 ALTER TABLE ADD COLUMN，不會重建表。

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import finance_monitor.db.types

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "event_entities",
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("entity_id", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("direction", sa.SmallInteger(), nullable=True),
        sa.CheckConstraint(
            "role IN ('subject', 'related', 'theme')", name=op.f("ck_event_entities_role")
        ),
        sa.CheckConstraint(
            "direction IS NULL OR direction IN (-1, 1)",
            name=op.f("ck_event_entities_direction_sign"),
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], name=op.f("fk_event_entities_entity_id_entities")
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["events.id"], name=op.f("fk_event_entities_event_id_events")
        ),
        sa.PrimaryKeyConstraint("event_id", "entity_id", name=op.f("pk_event_entities")),
    )
    op.create_table(
        "extractions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("article_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("prompt_version", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("input_mode", sa.Text(), nullable=False),
        sa.Column("output", sa.JSON(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("duplicate_of", sa.Integer(), nullable=True),
        sa.Column("similarity", sa.Double(), nullable=True),
        sa.Column("event_id", sa.Integer(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            finance_monitor.db.types.UTCDateTime(),
            server_default=sa.text("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "input_mode IN ('full', 'title')", name=op.f("ck_extractions_input_mode")
        ),
        sa.CheckConstraint(
            "status IN ('ok', 'irrelevant', 'duplicate', 'invalid', 'refused')",
            name=op.f("ck_extractions_status"),
        ),
        sa.ForeignKeyConstraint(
            ["article_id"], ["articles.id"], name=op.f("fk_extractions_article_id_articles")
        ),
        sa.ForeignKeyConstraint(
            ["duplicate_of"], ["articles.id"], name=op.f("fk_extractions_duplicate_of_articles")
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["events.id"], name=op.f("fk_extractions_event_id_events")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_extractions")),
        sa.UniqueConstraint("article_id", "prompt_version", name="uq_extractions_article_prompt"),
    )
    with op.batch_alter_table("extractions") as batch_op:
        batch_op.create_index(batch_op.f("ix_extractions_article_id"), ["article_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_extractions_event_id"), ["event_id"], unique=False)

    with op.batch_alter_table("articles") as batch_op:
        batch_op.add_column(sa.Column("summary", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("embedding", sa.LargeBinary(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("articles") as batch_op:
        batch_op.drop_column("embedding")
        batch_op.drop_column("summary")
    with op.batch_alter_table("extractions") as batch_op:
        batch_op.drop_index(batch_op.f("ix_extractions_event_id"))
        batch_op.drop_index(batch_op.f("ix_extractions_article_id"))
    op.drop_table("extractions")
    op.drop_table("event_entities")
