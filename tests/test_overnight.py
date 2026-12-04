"""隔夜快照：Yahoo 與期交所夜盤的解析、清單 CSV、寫入與 ref_close 的時間對齊。不連網。"""

from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import Asset, OvernightSnapshot, Price
from finance_monitor.ingest.http import FetchError
from finance_monitor.ingest.overnight import (
    Quote,
    parse_taifex_night,
    parse_yahoo_quote,
    take_snapshot,
)
from finance_monitor.ingest.tw_sources import FormatError
from finance_monitor.universe import read_market_assets, read_overnight_assets

# ---------- 解析 ----------


def _yahoo(closes: list[float | None], meta: dict | None = None) -> dict:
    return {
        "chart": {
            "result": [
                {
                    "meta": {"chartPreviousClose": 370.61, **(meta or {})},
                    "timestamp": [1796344200 + 300 * i for i in range(len(closes))],
                    "indicators": {"quote": [{"close": closes}]},
                }
            ],
            "error": None,
        }
    }


def test_yahoo_quote_takes_the_last_bar_including_post_market():
    quote = parse_yahoo_quote(_yahoo([376.0, 377.75, None]), "TSM")
    assert quote.last_price == 377.75
    assert quote.last_trade_at == datetime.fromtimestamp(1796344200 + 300, UTC)
    assert quote.ref_close == 370.61


def test_yahoo_quote_falls_back_to_regular_market_price():
    payload = _yahoo([], {"regularMarketPrice": 10002.3, "regularMarketTime": 1796336159})
    assert parse_yahoo_quote(payload, "^SOX").last_price == 10002.3
    with pytest.raises(FormatError):
        parse_yahoo_quote({"chart": {"result": [], "error": None}}, "^SOX")


def _taifex(*quotes: dict) -> dict:
    spot = {"SymbolID": "TXF-P", "CLastPrice": "", "CRefPrice": "42043.09"}
    return {"RtCode": "0", "RtMsg": "", "RtData": {"QuoteList": [spot, *quotes]}}


def test_taifex_night_picks_the_most_traded_month_and_rolls_the_date():
    near = {
        "SymbolID": "TXFL6-M", "CLastPrice": "42261.00", "CRefPrice": "42022.00",
        "CTotalVolume": "54397", "CDate": "20261203", "CTime": "045957",
    }  # fmt: skip
    far = {**near, "SymbolID": "TXFA7-M", "CLastPrice": "42328.00", "CTotalVolume": "315"}
    weekly = {**near, "SymbolID": "TXFW1-W", "CTotalVolume": "99999"}
    quote = parse_taifex_night(_taifex(far, near, weekly), "TXF")
    assert (quote.last_price, quote.ref_close) == (42261.0, 42022.0)
    assert quote.session_date == date(2026, 12, 3)
    # 夜盤 12/3 15:00 開始，04:59:57 已經是 12/4（台北）
    assert quote.last_trade_at == datetime(2026, 12, 3, 20, 59, 57, tzinfo=UTC)

    evening = {**near, "CTime": "213000"}
    assert parse_taifex_night(_taifex(evening), "TXF").last_trade_at == datetime(
        2026, 12, 3, 13, 30, tzinfo=UTC
    )


def test_taifex_night_without_trades_is_an_error():
    with pytest.raises(FormatError):
        parse_taifex_night(_taifex({"SymbolID": "TXFL6-M", "CLastPrice": ""}), "TXF")
    with pytest.raises(FormatError):
        parse_taifex_night({"RtCode": "1", "RtMsg": "error"}, "TXF")


# ---------- 清單 ----------


def test_overnight_csv_covers_the_baseline_regressors():
    rows = read_overnight_assets()
    ids = {r["id"] for r in rows}
    market = {r["id"]: r for r in read_market_assets()}
    adrs = {i for i, r in market.items() if r["asset_type"] == "adr"}
    assert {"idx:SOX", "idx:NDX"} | adrs <= ids
    assert {r["id"] for r in rows if r["new"]} == {"fut:TX", "fut:NQ"}


def test_overnight_csv_requires_asset_columns_for_new_assets(tmp_path: Path):
    path = tmp_path / "overnight.csv"
    header = "id,asset_type,code,name,market,timezone,source,source_code,note\n"
    path.write_text(header + "fut:XX,,,,,,yahoo,XX=F,\n", encoding="utf-8")
    with pytest.raises(ValueError, match="新的標的"):
        read_overnight_assets(path, known=set())
    path.write_text(header + "idx:SOX,,,,,,bloomberg,SOX,\n", encoding="utf-8")
    with pytest.raises(ValueError, match="source"):
        read_overnight_assets(path, known={"idx:SOX"})


# ---------- 寫入 ----------


class FakeQuotes:
    def __init__(self, quotes: dict[str, Quote | Exception]):
        self.quotes = quotes

    def quote(self, code: str, *, with_daily: bool = False) -> Quote:
        result = self.quotes[code]
        if isinstance(result, Exception):
            raise result
        return result


ROWS = [
    {"id": "fut:TX", "source": "taifex", "source_code": "TXF"},
    {"id": "idx:SOX", "source": "yahoo", "source_code": "^SOX"},
    {"id": "idx:NDX", "source": "yahoo", "source_code": "^NDX"},
    {"id": "adr:TSM", "source": "yahoo", "source_code": "TSM"},
    {"id": "fut:NQ", "source": "yahoo", "source_code": "NQ=F"},
]
# 2026-12-07（一）台北 08:45；前一個台股交易日是 12/4（五）
NOW = datetime(2026, 12, 7, 0, 45, tzinfo=UTC)


@pytest.fixture
def assets(fresh_engine: Engine) -> Engine:
    with Session(fresh_engine) as session, session.begin():
        for asset_id, tz in (
            ("idx:TAIEX", "Asia/Taipei"), ("fut:TX", "Asia/Taipei"),
            ("idx:SOX", "America/New_York"), ("idx:NDX", "America/New_York"),
            ("adr:TSM", "America/New_York"), ("fut:NQ", "America/New_York"),
        ):  # fmt: skip
            session.add(Asset(id=asset_id, asset_type="index", code=asset_id, name=asset_id,
                              timezone=tz))  # fmt: skip
        # prices 停在 12/3：台股 12/4 的行情排程沒跑成
        session.add(Price(asset_id="idx:TAIEX", date=date(2026, 12, 3), close=41000.0))
        for day, close in ((date(2026, 12, 1), 9400.0), (date(2026, 12, 2), 9500.0)):
            session.add(Price(asset_id="idx:SOX", date=day, close=close))
        for day, close in ((date(2026, 12, 2), 26900.0), (date(2026, 12, 3), 27000.0)):
            session.add(Price(asset_id="idx:NDX", date=day, close=close))
    return fresh_engine


@pytest.mark.db
def test_snapshot_aligns_regressor_refs_and_isolates_failures(assets: Engine):
    daily = ((date(2026, 12, 2), 9500.0), (date(2026, 12, 3), 9600.0), (date(2026, 12, 4), 9700.0))
    yahoo = FakeQuotes(
        {
            "^SOX": Quote(10000.0, NOW, 9700.0, daily=daily),
            "^NDX": Quote(27500.0, NOW, 27100.0),  # 沒有日線：用 prices
            "TSM": Quote(377.75, NOW, 370.61),  # 日線與 prices 都沒有：用來源的前一日收盤
            "NQ=F": FetchError("timeout"),
        }
    )
    taifex = FakeQuotes({"TXF": Quote(42261.0, NOW, 42022.0, session_date=date(2026, 12, 4))})
    summary = take_snapshot(
        assets,
        now=NOW,
        rows=ROWS,
        sources={"yahoo": yahoo, "taifex": taifex},
        regressors={"idx:SOX", "idx:NDX", "adr:TSM"},
    )
    assert summary.rows == 4 and list(summary.failed) == ["fut:NQ"]
    with Session(assets) as session:
        refs = {s.asset_id: s.ref_close for s in session.scalars(select(OvernightSnapshot))}
    # 前一個台股交易日取夜盤的 12/4（prices 只到 12/3）；迴歸變數取 12/4 以前的最後一筆收盤
    assert refs == {"idx:SOX": 9600.0, "idx:NDX": 27000.0, "adr:TSM": 370.61, "fut:TX": 42022.0}


@pytest.mark.db
def test_snapshot_requires_universe_sync(fresh_engine: Engine):
    with pytest.raises(RuntimeError, match="universe-sync"):
        take_snapshot(fresh_engine, now=NOW, rows=ROWS, sources={}, regressors=set())
