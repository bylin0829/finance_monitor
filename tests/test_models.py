from finance_monitor.db.models import Base

# spec「資料庫結構」一節列出的資料表
SPEC_TABLES = {
    "articles",
    "events",
    "event_articles",
    "event_factors",
    "entities",
    "relations",
    "assets",
    "prices",
    "factor_exposures",
    "overnight_snapshots",
    "calendar_events",
    "calendar_scenarios",
    "impacts",
    "reviews",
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
            if column.type.__class__.__name__ == "DateTime":
                assert column.type.timezone, f"{table.name}.{column.name} 必須是 timestamptz"
