"""初始資料表（spec v0.5「資料庫結構」，SQLite）

Revision ID: 0001
Revises:
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 只新增、不修改的表：任何 UPDATE／DELETE 都拒絕
APPEND_ONLY_TABLES = ("impacts", "factor_exposures")

# relations：唯一允許的修改是把 valid_to 從空值填上（關閉舊邊）。
# SQLite 觸發器無法動態比對整列，除了 valid_to 以外的欄位逐一列出；
# 之後替 relations 加欄位時，新的 migration 要重建這個觸發器並補上新欄位
# （tests/test_migrations.py 會檢查有沒有漏）。
RELATIONS_LOCKED_COLUMNS = (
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


def _create_triggers() -> None:
    for table in APPEND_ONLY_TABLES:
        for op_name in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER {table}_no_{op_name.lower()} BEFORE {op_name} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, 'append-only: {table} 只能新增，不能 {op_name}'); END"
            )

    op.execute(
        "CREATE TRIGGER relations_no_delete BEFORE DELETE ON relations "
        "BEGIN SELECT RAISE(ABORT, 'append-only: relations 不能刪除，請填 valid_to 關閉舊邊'); END"
    )
    changed = " OR ".join(f"NEW.{c} IS NOT OLD.{c}" for c in RELATIONS_LOCKED_COLUMNS)
    op.execute(
        "CREATE TRIGGER relations_only_close_valid_to BEFORE UPDATE ON relations "
        f"WHEN OLD.valid_to IS NOT NULL OR NEW.valid_to IS NULL OR {changed} "
        "BEGIN SELECT RAISE(ABORT, "
        "'append-only: relations 只能把 valid_to 從空值填上，其他修改請新增一筆'); END"
    )


def upgrade() -> None:
    op.create_table(
        "articles",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("lang", sa.Text(), nullable=True),
        sa.Column("body_hash", sa.Text(), nullable=True),
        sa.Column("ingest_mode", sa.Text(), server_default="live", nullable=False),
        sa.CheckConstraint(
            "ingest_mode IN ('live', 'backfill')", name=op.f("ck_articles_ingest_mode")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_articles")),
        sa.UniqueConstraint("url", name=op.f("uq_articles_url")),
    )
    with op.batch_alter_table("articles", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_articles_body_hash"), ["body_hash"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_articles_first_seen_at"), ["first_seen_at"], unique=False
        )

    op.create_table(
        "entities",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("aliases", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("us_ticker", sa.Text(), nullable=True),
        sa.Column("tw_code", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "type IN ('company', 'theme', 'country', 'agency', 'factor')",
            name=op.f("ck_entities_type"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_entities")),
        sa.UniqueConstraint("tw_code", name=op.f("uq_entities_tw_code")),
    )
    op.create_table(
        "assets",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("asset_type", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("entity_id", sa.Text(), nullable=True),
        sa.Column("market", sa.Text(), nullable=True),
        sa.Column("timezone", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "asset_type IN ('tw_stock', 'index', 'fx', 'rate', 'commodity', 'adr', 'future')",
            name=op.f("ck_assets_asset_type"),
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], name=op.f("fk_assets_entity_id_entities")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assets")),
    )
    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_assets_entity_id"), ["entity_id"], unique=False)

    op.create_table(
        "calendar_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("scheduled_at", sa.DateTime(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("entity_id", sa.Text(), nullable=True),
        sa.Column("indicator", sa.Text(), nullable=False),
        sa.Column("consensus", sa.Double(), nullable=True),
        sa.Column("consensus_source", sa.Text(), nullable=True),
        sa.Column("previous", sa.Double(), nullable=True),
        sa.Column("actual", sa.Double(), nullable=True),
        sa.Column("actual_source", sa.Text(), nullable=True),
        sa.Column("released_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "kind IN ('data', 'central_bank', 'earnings')", name=op.f("ck_calendar_events_kind")
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], name=op.f("fk_calendar_events_entity_id_entities")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_events")),
        sa.UniqueConstraint("indicator", "scheduled_at", name="uq_calendar_events_indicator_time"),
    )
    with op.batch_alter_table("calendar_events", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_calendar_events_scheduled_at"), ["scheduled_at"], unique=False
        )

    op.create_table(
        "relations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("from_id", sa.Text(), nullable=False),
        sa.Column("to_id", sa.Text(), nullable=False),
        sa.Column("relation_type", sa.Text(), nullable=False),
        sa.Column("direction", sa.SmallInteger(), nullable=False),
        sa.Column("weight", sa.Double(), nullable=False),
        sa.Column("exposure", sa.Double(), nullable=True),
        sa.Column("source_note", sa.Text(), nullable=False),
        sa.Column("verified_at", sa.Date(), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "relation_type IN ('self', 'supplier', 'customer', 'competitor', 'price_peer', 'theme', 'industry')",
            name=op.f("ck_relations_relation_type"),
        ),
        sa.CheckConstraint("direction IN (-1, 1)", name=op.f("ck_relations_direction_sign")),
        sa.CheckConstraint(
            "exposure IS NULL OR exposure BETWEEN 0 AND 1", name=op.f("ck_relations_exposure_range")
        ),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to >= valid_from", name=op.f("ck_relations_valid_period")
        ),
        sa.ForeignKeyConstraint(
            ["from_id"], ["entities.id"], name=op.f("fk_relations_from_id_entities")
        ),
        sa.ForeignKeyConstraint(
            ["to_id"], ["entities.id"], name=op.f("fk_relations_to_id_entities")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_relations")),
    )
    with op.batch_alter_table("relations", schema=None) as batch_op:
        batch_op.create_index(
            "ix_relations_from_valid", ["from_id", "valid_from", "valid_to"], unique=False
        )

    op.create_table(
        "calendar_scenarios",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("calendar_event_id", sa.Integer(), nullable=False),
        sa.Column("scenario", sa.Text(), nullable=False),
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("score", sa.Double(), nullable=False),
        sa.Column("path_explain", sa.Text(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(),
            server_default=sa.text("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "scenario IN ('above', 'below')", name=op.f("ck_calendar_scenarios_scenario")
        ),
        sa.ForeignKeyConstraint(
            ["asset_id"], ["assets.id"], name=op.f("fk_calendar_scenarios_asset_id_assets")
        ),
        sa.ForeignKeyConstraint(
            ["calendar_event_id"],
            ["calendar_events.id"],
            name=op.f("fk_calendar_scenarios_calendar_event_id_calendar_events"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_scenarios")),
    )
    with op.batch_alter_table("calendar_scenarios", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_calendar_scenarios_calendar_event_id"),
            ["calendar_event_id"],
            unique=False,
        )

    op.create_table(
        "events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("summary_zh", sa.Text(), nullable=False),
        sa.Column("surprise", sa.Double(), nullable=False),
        sa.Column("surprise_source", sa.Text(), nullable=False),
        sa.Column("novelty", sa.Double(), nullable=False),
        sa.Column("credibility", sa.Text(), nullable=False),
        sa.Column("first_article_id", sa.Integer(), nullable=False),
        sa.Column("calendar_event_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))"),
            nullable=False,
        ),
        sa.CheckConstraint("credibility IN ('A', 'B', 'C')", name=op.f("ck_events_credibility")),
        sa.CheckConstraint(
            "event_type IN ('EARN', 'ORDER', 'CAPEX', 'TRADE', 'GEO', 'MACRO', 'COMM', 'REG', 'SUPPLY')",
            name=op.f("ck_events_event_type"),
        ),
        sa.CheckConstraint(
            "surprise_source IN ('consensus', 'market_implied', 'guidance', 'llm')",
            name=op.f("ck_events_surprise_source"),
        ),
        sa.CheckConstraint("novelty BETWEEN 0 AND 1", name=op.f("ck_events_novelty_range")),
        sa.CheckConstraint("surprise BETWEEN -2 AND 2", name=op.f("ck_events_surprise_range")),
        sa.ForeignKeyConstraint(
            ["calendar_event_id"],
            ["calendar_events.id"],
            name=op.f("fk_events_calendar_event_id_calendar_events"),
        ),
        sa.ForeignKeyConstraint(
            ["first_article_id"], ["articles.id"], name=op.f("fk_events_first_article_id_articles")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_events")),
    )
    op.create_table(
        "factor_exposures",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("regressor_id", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("rho", sa.Double(), nullable=False),
        sa.Column("beta", sa.Double(), nullable=False),
        sa.Column("t_stat", sa.Double(), nullable=False),
        sa.Column("n", sa.SmallInteger(), nullable=False),
        sa.Column("lag_days", sa.SmallInteger(), nullable=False),
        sa.Column("window_end", sa.Date(), nullable=False),
        sa.Column(
            "estimated_at",
            sa.DateTime(),
            server_default=sa.text("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "model IN ('factor', 'baseline')", name=op.f("ck_factor_exposures_model")
        ),
        sa.ForeignKeyConstraint(
            ["asset_id"], ["assets.id"], name=op.f("fk_factor_exposures_asset_id_assets")
        ),
        sa.ForeignKeyConstraint(
            ["regressor_id"], ["assets.id"], name=op.f("fk_factor_exposures_regressor_id_assets")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_factor_exposures")),
        sa.UniqueConstraint(
            "asset_id", "regressor_id", "model", "window_end", name="uq_factor_exposures_version"
        ),
    )
    op.create_table(
        "overnight_snapshots",
        sa.Column("taken_at", sa.DateTime(), nullable=False),
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("last_price", sa.Double(), nullable=False),
        sa.Column("last_trade_at", sa.DateTime(), nullable=True),
        sa.Column("ref_close", sa.Double(), nullable=True),
        sa.ForeignKeyConstraint(
            ["asset_id"], ["assets.id"], name=op.f("fk_overnight_snapshots_asset_id_assets")
        ),
        sa.PrimaryKeyConstraint("taken_at", "asset_id", name=op.f("pk_overnight_snapshots")),
    )
    op.create_table(
        "prices",
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("open", sa.Double(), nullable=True),
        sa.Column("high", sa.Double(), nullable=True),
        sa.Column("low", sa.Double(), nullable=True),
        sa.Column("close", sa.Double(), nullable=False),
        sa.Column("volume", sa.Double(), nullable=True),
        sa.Column("adj_close", sa.Double(), nullable=True),
        sa.ForeignKeyConstraint(
            ["asset_id"], ["assets.id"], name=op.f("fk_prices_asset_id_assets")
        ),
        sa.PrimaryKeyConstraint("asset_id", "date", name=op.f("pk_prices")),
    )
    op.create_table(
        "event_articles",
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("article_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["article_id"], ["articles.id"], name=op.f("fk_event_articles_article_id_articles")
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["events.id"], name=op.f("fk_event_articles_event_id_events")
        ),
        sa.PrimaryKeyConstraint("event_id", "article_id", name=op.f("pk_event_articles")),
    )
    op.create_table(
        "event_factors",
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("factor_id", sa.Text(), nullable=False),
        sa.Column("direction", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint("direction IN (-1, 1)", name=op.f("ck_event_factors_direction_sign")),
        sa.ForeignKeyConstraint(
            ["event_id"], ["events.id"], name=op.f("fk_event_factors_event_id_events")
        ),
        sa.ForeignKeyConstraint(
            ["factor_id"], ["entities.id"], name=op.f("fk_event_factors_factor_id_entities")
        ),
        sa.PrimaryKeyConstraint("event_id", "factor_id", name=op.f("pk_event_factors")),
    )
    op.create_table(
        "impacts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("score", sa.Double(), nullable=False),
        sa.Column("direction", sa.SmallInteger(), nullable=False),
        sa.Column("confidence", sa.Text(), nullable=False),
        sa.Column("horizon", sa.SmallInteger(), nullable=False),
        sa.Column("path_explain", sa.Text(), nullable=False),
        sa.Column("model_version", sa.Text(), nullable=False),
        sa.Column("graph_as_of", sa.DateTime(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "confidence IN ('high', 'medium', 'low')", name=op.f("ck_impacts_confidence")
        ),
        sa.CheckConstraint("direction IN (-1, 1)", name=op.f("ck_impacts_direction_sign")),
        sa.CheckConstraint("horizon IN (1, 3, 5)", name=op.f("ck_impacts_horizon_days")),
        sa.ForeignKeyConstraint(
            ["asset_id"], ["assets.id"], name=op.f("fk_impacts_asset_id_assets")
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["events.id"], name=op.f("fk_impacts_event_id_events")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_impacts")),
    )
    with op.batch_alter_table("impacts", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_impacts_asset_id"), ["asset_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_impacts_event_id"), ["event_id"], unique=False)

    op.create_table(
        "reviews",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("impact_id", sa.Integer(), nullable=False),
        sa.Column("verdict", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))"),
            nullable=False,
        ),
        sa.CheckConstraint("verdict IN ('agree', 'disagree')", name=op.f("ck_reviews_verdict")),
        sa.ForeignKeyConstraint(
            ["impact_id"], ["impacts.id"], name=op.f("fk_reviews_impact_id_impacts")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reviews")),
    )
    with op.batch_alter_table("reviews", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_reviews_impact_id"), ["impact_id"], unique=False)

    _create_triggers()


def downgrade() -> None:
    with op.batch_alter_table("reviews", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_reviews_impact_id"))

    op.drop_table("reviews")
    with op.batch_alter_table("impacts", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_impacts_event_id"))
        batch_op.drop_index(batch_op.f("ix_impacts_asset_id"))

    op.drop_table("impacts")
    op.drop_table("event_factors")
    op.drop_table("event_articles")
    op.drop_table("prices")
    op.drop_table("overnight_snapshots")
    op.drop_table("factor_exposures")
    op.drop_table("events")
    with op.batch_alter_table("calendar_scenarios", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_calendar_scenarios_calendar_event_id"))

    op.drop_table("calendar_scenarios")
    with op.batch_alter_table("relations", schema=None) as batch_op:
        batch_op.drop_index("ix_relations_from_valid")

    op.drop_table("relations")
    with op.batch_alter_table("calendar_events", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_calendar_events_scheduled_at"))

    op.drop_table("calendar_events")
    with op.batch_alter_table("assets", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_assets_entity_id"))

    op.drop_table("assets")
    op.drop_table("entities")
    with op.batch_alter_table("articles", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_articles_first_seen_at"))
        batch_op.drop_index(batch_op.f("ix_articles_body_hash"))

    op.drop_table("articles")
