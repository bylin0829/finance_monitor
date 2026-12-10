"""外資籌碼：tw_stocks、market_quotes、inst_flows、foreign_holdings、chip_fetches、flow_alerts
（spec「外資籌碼觀察」v0.26）

全市場上市櫃普通股的行情、三大法人買賣超與外資持股，以股票代號為鍵，不放進 assets。
都不是只新增的表，不需要觸發器。

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from finance_monitor.db.types import UTCDateTime

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NOW = sa.text("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))")


def _code_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["code"], ["tw_stocks.code"], name=op.f(f"fk_{table}_code_tw_stocks")
    )


def _daily_table(table: str, *columns: sa.Column) -> None:
    op.create_table(
        table,
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        *columns,
        _code_fk(table),
        sa.PrimaryKeyConstraint("date", "code", name=op.f(f"pk_{table}")),
    )
    with op.batch_alter_table(table) as batch_op:
        batch_op.create_index(batch_op.f(f"ix_{table}_code"), ["code"], unique=False)


def upgrade() -> None:
    op.create_table(
        "tw_stocks",
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("market", sa.Text(), nullable=False),
        sa.CheckConstraint("market IN ('TWSE', 'TPEx')", name=op.f("ck_tw_stocks_market")),
        sa.PrimaryKeyConstraint("code", name=op.f("pk_tw_stocks")),
    )
    op.create_table(
        "chip_fetches",
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("rows", sa.Integer(), nullable=False),
        sa.Column("fetched_at", UTCDateTime(), server_default=NOW, nullable=False),
        sa.PrimaryKeyConstraint("source", "date", name=op.f("pk_chip_fetches")),
    )
    op.create_table(
        "flow_alerts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("recipient", sa.Text(), nullable=False),
        sa.Column("sent_at", UTCDateTime(), server_default=NOW, nullable=False),
        _code_fk("flow_alerts"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_flow_alerts")),
        sa.UniqueConstraint("code", "date", name="uq_flow_alerts_code_date"),
    )
    _daily_table(
        "foreign_holdings",
        sa.Column("shares_issued", sa.Integer(), nullable=False),
        sa.Column("foreign_shares", sa.Integer(), nullable=False),
        sa.Column("foreign_ratio", sa.Double(), nullable=False),
        sa.Column("limit_ratio", sa.Double(), nullable=True),
    )
    _daily_table(
        "inst_flows",
        sa.Column("foreign_buy", sa.Integer(), nullable=False),
        sa.Column("foreign_sell", sa.Integer(), nullable=False),
        sa.Column("foreign_net", sa.Integer(), nullable=False),
        sa.Column("foreign_dealer_net", sa.Integer(), nullable=False),
        sa.Column("trust_net", sa.Integer(), nullable=False),
        sa.Column("dealer_net", sa.Integer(), nullable=False),
        sa.Column("total_net", sa.Integer(), nullable=False),
    )
    _daily_table(
        "market_quotes",
        sa.Column("open", sa.Double(), nullable=True),
        sa.Column("high", sa.Double(), nullable=True),
        sa.Column("low", sa.Double(), nullable=True),
        sa.Column("close", sa.Double(), nullable=False),
        sa.Column("ref_price", sa.Double(), nullable=True),
        sa.Column("next_ref", sa.Double(), nullable=True),
        sa.Column("volume", sa.Double(), nullable=False),
        sa.Column("value", sa.Double(), nullable=False),
    )


def downgrade() -> None:
    for table in ("market_quotes", "inst_flows", "foreign_holdings"):
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_index(batch_op.f(f"ix_{table}_code"))
        op.drop_table(table)
    op.drop_table("flow_alerts")
    op.drop_table("chip_fetches")
    op.drop_table("tw_stocks")
