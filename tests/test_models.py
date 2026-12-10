from sqlalchemy import DateTime
from sqlalchemy.types import TypeDecorator

from finance_monitor.db.models import Base
from finance_monitor.db.types import UTCDateTime

# spec「資料庫結構」一節列出的資料表
SPEC_TABLES = {
    "alerts",
    "llm_batches",
    "pipeline_cursors",
    "articles",
    "events",
    "event_articles",
    "event_factors",
    "event_entities",
    "extractions",
    "entities",
    "relations",
    "assets",
    "prices",
    "price_adjustments",
    "index_weights",
    "factor_exposures",
    "overnight_snapshots",
    "calendar_events",
    "calendar_scenarios",
    "impacts",
    "impact_paths",
    "reviews",
    # 外資籌碼（v0.26）：全市場個股以代號為鍵，不放進 assets
    "tw_stocks",
    "market_quotes",
    "inst_flows",
    "foreign_holdings",
    "chip_fetches",
    "flow_alerts",
}


def test_all_spec_tables_are_defined():
    assert set(Base.metadata.tables) == SPEC_TABLES


def test_impacts_target_assets_not_tw_code():
    # 預測對象是 asset_id，之後加入新台幣等資產時不必改表
    columns = Base.metadata.tables["impacts"].columns
    assert "asset_id" in columns
    assert "tw_code" not in columns


def test_all_timestamps_are_timezone_aware():
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, DateTime | TypeDecorator):
                assert isinstance(column.type, UTCDateTime), (
                    f"{table.name}.{column.name} 必須用 UTCDateTime"
                )
