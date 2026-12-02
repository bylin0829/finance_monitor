"""市場指標的寫入、失敗隔離與 CSV 匯入。來源用假的，不連網。"""

import re
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import Asset, Entity, Price
from finance_monitor.factors import FACTOR_CODES, FACTORS, sync_factors
from finance_monitor.ingest.http import FetchError
from finance_monitor.ingest.market_prices import import_prices_csv, update_market_prices
from finance_monitor.ingest.tw_sources import DailyBar
from finance_monitor.universe import read_market_assets, sync_assets

ROOT = Path(__file__).resolve().parents[1]


def test_factors_match_spec_table():
    """因子代碼是固定分類，必須和 spec「因子層」的表一致。"""
    spec = (ROOT / "docs" / "spec.md").read_text(encoding="utf-8")
    section = spec[spec.index("## 因子層") : spec.index("**事件 → 因子**")]
    spec_codes = tuple(
        c.replace("\\_", "_") for c in re.findall(r"^\| ([A-Z\\_]+) \|", section, re.M)
    )
    assert spec_codes == FACTOR_CODES


def test_every_factor_has_a_proxy_asset():
    rows = {r["id"]: r for r in read_market_assets()}
    for code, _, proxy in FACTORS:
        assert rows[proxy]["entity_id"] == code


class FakeSource:
    def __init__(self, bars: list[DailyBar] | None = None, error: Exception | None = None):
        self.bars, self.error = bars or [], error
        self.calls: list[tuple[str, date, date]] = []

    def fetch(self, code: str, start: date, end: date) -> list[DailyBar]:
        self.calls.append((code, start, end))
        if self.error:
            raise self.error
        return [b for b in self.bars if start <= b.date <= end]


ROWS = [
    {
        "id": "idx:SOX",
        "asset_type": "index",
        "code": "SOX",
        "name": "費半",
        "market": "US",
        "timezone": "America/New_York",
        "entity_id": "SEMI",
        "source": "yahoo",
        "source_code": "^SOX",
    },
    {
        "id": "rate:US10Y",
        "asset_type": "rate",
        "code": "US10Y",
        "name": "美債 10 年",
        "market": "US",
        "timezone": "America/New_York",
        "entity_id": "US_RATE",
        "source": "fred",
        "source_code": "DGS10",
    },
]


@pytest.fixture
def engine(fresh_engine: Engine) -> Engine:
    with Session(fresh_engine) as session, session.begin():
        sync_factors(session)
        sync_assets(session, ROWS)
    return fresh_engine


def _closes(engine: Engine, asset_id: str) -> list[tuple[date, float, float | None]]:
    with Session(engine) as session:
        return [
            (p.date, p.close, p.adj_close)
            for p in session.scalars(
                select(Price).where(Price.asset_id == asset_id).order_by(Price.date)
            )
        ]


@pytest.mark.db
def test_sync_factors_and_proxy_entity(engine: Engine):
    with Session(engine) as session:
        factors = session.scalars(select(Entity.id).where(Entity.type == "factor")).all()
        assert sorted(factors) == sorted(FACTOR_CODES)
        assert session.get(Asset, "idx:SOX").entity_id == "SEMI"


@pytest.mark.db
def test_update_writes_series_and_isolates_failures(engine: Engine):
    yahoo = FakeSource(
        [
            DailyBar("^SOX", date(2026, 11, 27), 1.0, 2.0, 0.5, 100.0, 10.0, 99.0),
            DailyBar("^SOX", date(2026, 11, 30), 1.0, 2.0, 0.5, 101.0, 10.0),
            DailyBar("^SOX", date(2022, 12, 30), 1.0, 2.0, 0.5, 90.0, 10.0),  # 範圍外
        ]
    )
    fred = FakeSource(error=FetchError("timeout"))
    summary = update_market_prices(
        date(2023, 1, 1), date(2026, 12, 2), engine=engine, rows=ROWS,
        sources={"yahoo": yahoo, "fred": fred},
    )  # fmt: skip

    assert yahoo.calls == [("^SOX", date(2023, 1, 1), date(2026, 12, 2))]
    assert summary.rows == {"idx:SOX": 2}
    assert list(summary.failed) == ["rate:US10Y"]
    # 來源有還原價就用來源的，沒有就等於收盤價
    assert _closes(engine, "idx:SOX") == [
        (date(2026, 11, 27), 100.0, 99.0),
        (date(2026, 11, 30), 101.0, 101.0),
    ]

    # 重抓時覆蓋（例：Yahoo 在新的除息後改了整段還原價）
    yahoo.bars[0] = DailyBar("^SOX", date(2026, 11, 27), 1.0, 2.0, 0.5, 100.0, 10.0, 98.0)
    update_market_prices(
        date(2023, 1, 1), date(2026, 12, 2), engine=engine, rows=ROWS[:1],
        sources={"yahoo": yahoo},
    )  # fmt: skip
    assert _closes(engine, "idx:SOX")[0] == (date(2026, 11, 27), 100.0, 98.0)


@pytest.mark.db
def test_update_requires_synced_assets(fresh_engine: Engine):
    with pytest.raises(RuntimeError, match="universe-sync"):
        update_market_prices(
            date(2023, 1, 1), date(2026, 12, 2), engine=fresh_engine, rows=ROWS,
            sources={"yahoo": FakeSource(), "fred": FakeSource()},
        )  # fmt: skip


@pytest.mark.db
def test_import_prices_csv(engine: Engine, tmp_path: Path):
    path = tmp_path / "scfi.csv"
    path.write_text("﻿date,close\n2025-01-03,2505.17\n2025-01-10,2292.6\n", encoding="utf-8")
    assert import_prices_csv(engine, "idx:SOX", path) == 2
    assert _closes(engine, "idx:SOX") == [
        (date(2025, 1, 3), 2505.17, 2505.17),
        (date(2025, 1, 10), 2292.6, 2292.6),
    ]

    bad = tmp_path / "bad.csv"
    bad.write_text("day,value\n2025-01-03,1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="date 與 close"):
        import_prices_csv(engine, "idx:SOX", bad)
    with pytest.raises(ValueError, match="assets 表沒有"):
        import_prices_csv(engine, "idx:NOPE", path)
