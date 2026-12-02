from pathlib import Path

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import Asset
from finance_monitor.ingest.tw_prices import INDEX_ASSET_IDS
from finance_monitor.universe import read_market_assets, read_universe, sync_assets


def test_checked_in_universe_is_valid():
    rows = read_universe()
    ids = {r["id"] for r in rows}
    assert set(INDEX_ASSET_IDS.values()) <= ids
    stocks = [r for r in rows if r["asset_type"] == "tw_stock"]
    assert len(stocks) >= 150  # 0050 + 0051 約 150 檔，再加上 spec 名單的個股
    # spec 點名的上櫃股要標對市場
    market = {r["code"]: r["market"] for r in stocks}
    assert market["5347"] == market["3680"] == "TPEx"
    assert market["2330"] == "TWSE"
    assert all(r["id"] == f"tw:{r['code']}" for r in stocks)


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("tw:1,tw_stock,1,x,NYSE,Asia/Taipei,", "market"),
        ("tw:1,stock,1,x,TWSE,Asia/Taipei,", "asset_type"),
        ("tw:1,tw_stock,,x,TWSE,Asia/Taipei,", "缺少欄位"),
    ],
)
def test_invalid_rows_are_rejected(tmp_path: Path, line: str, message: str):
    path = tmp_path / "u.csv"
    path.write_text(f"id,asset_type,code,name,market,timezone,note\n{line}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        read_universe(path)


@pytest.mark.db
def test_sync_adds_updates_and_keeps_removed(fresh_engine: Engine):
    row = {
        "id": "tw:2330",
        "asset_type": "tw_stock",
        "code": "2330",
        "name": "台積電",
        "market": "TWSE",
        "timezone": "Asia/Taipei",
    }
    other = {**row, "id": "tw:2317", "code": "2317", "name": "鴻海"}
    with Session(fresh_engine) as session, session.begin():
        first = sync_assets(session, [row, other])
    with Session(fresh_engine) as session, session.begin():
        second = sync_assets(session, [{**row, "name": "台灣積體電路"}])

    assert first.added == ["tw:2330", "tw:2317"]
    assert (second.added, second.updated, second.not_in_csv) == ([], ["tw:2330"], ["tw:2317"])
    with Session(fresh_engine) as session:
        names = {r.id: r.name for r in session.execute(select(Asset.id, Asset.name))}
    assert names == {"tw:2330": "台灣積體電路", "tw:2317": "鴻海"}


def test_checked_in_market_assets_are_valid():
    rows = read_market_assets()
    sources = {r["id"]: r["source"] for r in rows}
    # spec 的隔夜指標：4 檔 ADR、費城半導體、那斯達克 100
    assert {"adr:TSM", "adr:UMC", "adr:ASX", "adr:CHT", "idx:SOX", "idx:NDX"} <= set(sources)
    assert sources["fx:USDTWD"] == "cbc"


def test_market_assets_reject_unknown_source(tmp_path: Path):
    path = tmp_path / "m.csv"
    path.write_text(
        "id,asset_type,code,name,market,timezone,entity_id,source,source_code\n"
        "idx:X,index,X,x,US,America/New_York,,stooq,^x\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="source"):
        read_market_assets(path)
