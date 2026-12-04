"""因子代理指標與隔夜指標的日線：依 seeds/market_assets.csv 的 source 抓取並寫入 prices。

每個序列一個請求就能拿到整段歷史，所以每次都重抓 DEFAULT_HISTORY_START 以後的全部資料：
Yahoo 的 ADR 還原價在新的除息後會整段改變，整段重抓才會一致。

adj_close：來源有提供時用來源的（Yahoo）；其他序列沒有除權息，adj_close = close。
"""

import csv
import logging
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

from sqlalchemy import Engine, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.clock import taipei_today
from finance_monitor.db.models import Asset, Price
from finance_monitor.db.session import write_session
from finance_monitor.ingest.http import FetchError
from finance_monitor.ingest.market_sources import (
    CbcSource,
    CsindexSource,
    FredSource,
    SseSource,
    YahooSource,
)
from finance_monitor.ingest.tw_prices import DEFAULT_HISTORY_START
from finance_monitor.ingest.tw_sources import DailyBar, FormatError, parse_number
from finance_monitor.universe import read_market_assets

log = logging.getLogger(__name__)

PRICE_COLUMNS = ("open", "high", "low", "close", "volume", "adj_close")


class Source(Protocol):
    def fetch(self, source_code: str, start: date, end: date) -> list[DailyBar]: ...


def default_sources() -> dict[str, Source]:
    return {
        "fred": FredSource(),
        "yahoo": YahooSource(),
        "csindex": CsindexSource(),
        "cbc": CbcSource(),
        "sse": SseSource(),
    }


@dataclass
class MarketSummary:
    rows: dict[str, int] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)


def upsert_prices(session: Session, asset_id: str, bars: list[DailyBar]) -> int:
    rows = [
        {
            "asset_id": asset_id,
            "date": b.date,
            "open": b.open,
            "high": b.high,
            "low": b.low,
            "close": b.close,
            "volume": b.volume,
            "adj_close": b.adj_close if b.adj_close is not None else b.close,
        }
        for b in bars
    ]
    if rows:
        stmt = insert(Price)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["asset_id", "date"],
                set_={c: stmt.excluded[c] for c in PRICE_COLUMNS},
            ),
            rows,
        )
    return len(rows)


def update_market_prices(
    start: date,
    end: date,
    *,
    engine: Engine,
    rows: list[dict[str, str]] | None = None,
    sources: dict[str, Source] | None = None,
) -> MarketSummary:
    """抓 market_assets.csv 的所有序列。一個來源失敗不影響其他序列，失敗的記在 failed。"""
    rows = rows if rows is not None else read_market_assets()
    sources = sources or default_sources()
    with Session(engine) as session:
        known = set(session.scalars(select(Asset.id)))
    missing = [r["id"] for r in rows if r["id"] not in known]
    if missing:
        raise RuntimeError(
            f"assets 表缺少 {', '.join(missing)}，請先執行 `finance-monitor universe-sync`"
        )

    summary = MarketSummary()
    for row in rows:
        asset_id = row["id"]
        try:
            bars = sources[row["source"]].fetch(row["source_code"], start, end)
        except (FetchError, FormatError) as exc:
            log.error("%s（%s %s）抓取失敗：%s", asset_id, row["source"], row["source_code"], exc)
            summary.failed[asset_id] = str(exc)
            continue
        with write_session(engine) as session, session.begin():
            summary.rows[asset_id] = upsert_prices(session, asset_id, bars)
    log.info(
        "市場指標 %s～%s：%d 個序列共 %d 筆，失敗 %d 個",
        start,
        end,
        len(summary.rows),
        sum(summary.rows.values()),
        len(summary.failed),
    )
    return summary


def daily_update(engine: Engine | None = None) -> MarketSummary:
    """排程用：整段重抓（每個序列一個請求）。"""
    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    return update_market_prices(DEFAULT_HISTORY_START, taipei_today(), engine=engine)


def import_prices_csv(engine: Engine, asset_id: str, path: Path) -> int:
    """從 CSV 匯入某個標的的歷史行情（例：另外取得的 SCFI 歷史）。

    必要欄位 date（YYYY-MM-DD）與 close；open、high、low、volume、adj_close 可省略。
    已有的日期會被覆蓋。
    """
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or not {"date", "close"} <= set(reader.fieldnames):
            raise ValueError(f"{path.name} 需要 date 與 close 欄位，收到 {reader.fieldnames}")
        bars = []
        for i, r in enumerate(reader, start=2):
            close = parse_number(r["close"])
            if close is None:
                raise ValueError(f"{path.name} 第 {i} 行 close 不是數字：{r['close']!r}")
            bars.append(
                DailyBar(
                    asset_id,
                    date.fromisoformat(r["date"].strip()),
                    parse_number(r.get("open")),
                    parse_number(r.get("high")),
                    parse_number(r.get("low")),
                    close,
                    parse_number(r.get("volume")),
                    parse_number(r.get("adj_close")),
                )
            )
    with write_session(engine) as session, session.begin():
        if session.get(Asset, asset_id) is None:
            raise ValueError(f"assets 表沒有 {asset_id}")
        return upsert_prices(session, asset_id, bars)
