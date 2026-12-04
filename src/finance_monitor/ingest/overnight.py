"""隔夜快照（spec「驗證方法」的已反映程度、「畫面規劃」的隔夜摘要）：每天台北 08:45 抓一次
隔夜指標的最新報價，寫入 overnight_snapshots。清單在 seeds/overnight_assets.csv。

- Yahoo（ADR、費半、那斯達克 100、那斯達克期貨、美元兌新台幣）：chart 介面加 includePrePost，
  最後一根 bar 是最新成交（ADR 含盤後）。
- 期交所（台指期夜盤）：mis.taifex.com.tw 的行情介面，MarketType = 1 是盤後交易時段；
  夜盤結束（05:00）後仍查得到，取成交量最大的月份。

ref_close 是算「隔夜變動」的基準：
- 「照抄隔夜」基準的迴歸變數（費半、那斯達克 100、ADR）：和估計係數時的時間對齊相同，取
  「日期早於前一個台股交易日」的最後一筆收盤（exposures.factor_changes 的 lagged 對齊）。
  台股連假時變動會累積，美股休市時不會重複計算。
  - 前一個台股交易日：夜盤所屬的交易日（夜盤是那天收盤後開始的），和 prices 裡加權指數的
    最後一天，取較晚的；不只靠 prices，是因為台股行情那天的排程可能沒跑成。
  - 收盤價：快照時另外向 Yahoo 抓最近一個月的日線（prices 裡的那斯達克 100 來自 FRED，
    晚一天才有）；抓不到時用 prices，再沒有就用來源的前一日收盤。
- 只在頁首顯示的（台指期夜盤、那斯達克期貨、美元兌新台幣）：來源的參考價（夜盤是日盤結算價、
  其他是前一日收盤）。
"""

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Protocol

from sqlalchemy import Engine, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.clock import TAIPEI, UTC, to_utc, utc_now
from finance_monitor.db.models import Asset, OvernightSnapshot, Price
from finance_monitor.db.session import write_session
from finance_monitor.ingest.http import FetchError, ThrottledClient
from finance_monitor.ingest.market_sources import YAHOO_CHART, parse_yahoo_chart
from finance_monitor.ingest.tw_prices import INDEX_ASSET_IDS, TWSE
from finance_monitor.ingest.tw_sources import FormatError, parse_number
from finance_monitor.universe import adr_underlyings, read_overnight_assets

log = logging.getLogger(__name__)

TAIFEX_QUOTES = "https://mis.taifex.com.tw/futures/api/getQuoteList"
NIGHT_SESSION = "1"  # MarketType：0 = 一般交易時段，1 = 盤後交易時段
NIGHT_OPEN = time(15, 0)
CALENDAR_ASSET = INDEX_ASSET_IDS[TWSE]


@dataclass(frozen=True)
class Quote:
    last_price: float
    last_trade_at: datetime | None
    ref_close: float | None  # 來源的參考價（前一日收盤或日盤結算價）
    session_date: date | None = None  # 期交所：夜盤所屬的台股交易日
    daily: tuple[tuple[date, float], ...] = ()  # 最近的日線收盤（with_daily 時才有）


class QuoteSource(Protocol):
    def quote(self, source_code: str, *, with_daily: bool = False) -> Quote: ...


# ---------- Yahoo ----------


def parse_yahoo_quote(payload: dict[str, Any], code: str) -> Quote:
    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise FormatError(f"Yahoo {code}：{chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise FormatError(f"Yahoo {code}：沒有 result")
    result = results[0]
    meta = result.get("meta") or {}
    timestamps = result.get("timestamp") or []
    closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    last = next(
        ((ts, c) for ts, c in zip(reversed(timestamps), reversed(closes), strict=False) if c),
        None,
    )
    if last is not None:
        price, at = float(last[1]), datetime.fromtimestamp(last[0], UTC)
    elif meta.get("regularMarketPrice") is not None:
        price = float(meta["regularMarketPrice"])
        ts = meta.get("regularMarketTime")
        at = datetime.fromtimestamp(ts, UTC) if ts else None
    else:
        raise FormatError(f"Yahoo {code}：沒有報價")
    ref = meta.get("chartPreviousClose") or meta.get("previousClose")
    return Quote(price, at, float(ref) if ref else None)


class YahooQuoteSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0, retries=2, backoff=5.0)

    def quote(self, symbol: str, *, with_daily: bool = False) -> Quote:
        payload = self.http.get_json(
            YAHOO_CHART.format(symbol=symbol),
            {"range": "1d", "interval": "5m", "includePrePost": "true"},
        )
        quote = parse_yahoo_quote(payload, symbol)
        if not with_daily:
            return quote
        now = datetime.now(UTC)
        daily = self.http.get_json(
            YAHOO_CHART.format(symbol=symbol), {"range": "1mo", "interval": "1d"}
        )
        bars = parse_yahoo_chart(daily, symbol, now)  # 還沒收盤的那根會被丟掉
        return replace(quote, daily=tuple((b.date, b.close) for b in bars))


# ---------- 期交所夜盤 ----------


def parse_taifex_night(payload: dict[str, Any], product: str) -> Quote:
    """QuoteList 第一筆是現貨，之後是各月份（SymbolID 例：TXFL6-M）。週選、價差等不取。
    CDate 是夜盤所屬的交易日，夜盤 15:00 開始；CTime 在 15:00 以前代表已經跨到隔天。"""
    if str(payload.get("RtCode")) != "0":
        raise FormatError(f"期交所 {product}：{payload.get('RtMsg')}")
    pattern = re.compile(rf"^{re.escape(product)}[A-L]\d-M$")
    contracts = [
        q
        for q in (payload.get("RtData") or {}).get("QuoteList") or []
        if pattern.match(str(q.get("SymbolID", ""))) and parse_number(q.get("CLastPrice"))
    ]
    if not contracts:
        raise FormatError(f"期交所 {product}：夜盤沒有成交")
    main = max(contracts, key=lambda q: parse_number(q.get("CTotalVolume")) or 0)
    at = None
    day, clock = str(main.get("CDate", "")), str(main.get("CTime", ""))
    if len(day) == 8 and len(clock) == 6:
        local = datetime(
            int(day[:4]), int(day[4:6]), int(day[6:]),
            int(clock[:2]), int(clock[2:4]), int(clock[4:]), tzinfo=TAIPEI,
        )  # fmt: skip
        if local.time() < NIGHT_OPEN:
            local += timedelta(days=1)
        at = local.astimezone(UTC)
    session_date = (
        date(int(day[:4]), int(day[4:6]), int(day[6:])) if len(day) == 8 and day.isdigit() else None
    )
    return Quote(
        parse_number(main["CLastPrice"]), at, parse_number(main.get("CRefPrice")), session_date
    )


class TaifexNightSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0, retries=2, backoff=5.0)

    def quote(self, product: str, *, with_daily: bool = False) -> Quote:
        payload = self.http.post_json(
            TAIFEX_QUOTES,
            {
                "MarketType": NIGHT_SESSION,
                "SymbolType": "F",
                "KindID": "1",
                "CID": product,
                "ExpireMonth": "",
                "RowSize": "全部",
                "PageNo": "",
                "SortColumn": "",
                "AscDesc": "A",
            },
        )
        return parse_taifex_night(payload, product)


def default_sources() -> dict[str, QuoteSource]:
    return {"yahoo": YahooQuoteSource(), "taifex": TaifexNightSource()}


# ---------- 快照 ----------


def baseline_regressors() -> set[str]:
    from finance_monitor.baseline import COMMON_REGRESSORS

    return {*COMMON_REGRESSORS, *adr_underlyings().values()}


def previous_tw_day(session: Session, today: date) -> date | None:
    """today（台北日期）以前的最後一個台股交易日。"""
    return session.scalar(
        select(func.max(Price.date)).where(Price.asset_id == CALENDAR_ASSET, Price.date < today)
    )


def close_before(daily: tuple[tuple[date, float], ...], before: date) -> float | None:
    earlier = [close for day, close in daily if day < before]
    return earlier[-1] if earlier else None


def aligned_ref(session: Session, asset_id: str, before: date) -> float | None:
    """prices 裡日期早於 before 的最後一筆收盤（和基準係數的時間對齊相同）。"""
    return session.scalar(
        select(Price.close)
        .where(Price.asset_id == asset_id, Price.date < before)
        .order_by(Price.date.desc())
        .limit(1)
    )


@dataclass
class SnapshotSummary:
    taken_at: datetime
    rows: int = 0
    failed: dict[str, str] = field(default_factory=dict)


def take_snapshot(
    engine: Engine,
    *,
    now: datetime | None = None,
    rows: list[dict[str, str]] | None = None,
    sources: dict[str, QuoteSource] | None = None,
    regressors: set[str] | None = None,
) -> SnapshotSummary:
    """抓 overnight_assets.csv 的所有報價，以同一個 taken_at 寫入。一個來源失敗不影響其他的。"""
    now = to_utc(now or utc_now())
    rows = rows if rows is not None else read_overnight_assets()
    sources = sources or default_sources()
    regressors = baseline_regressors() if regressors is None else regressors
    summary = SnapshotSummary(taken_at=now)
    with Session(engine) as session:
        known = set(session.scalars(select(Asset.id)))
        missing = [r["id"] for r in rows if r["id"] not in known]
        if missing:
            raise RuntimeError(
                f"assets 表缺少 {', '.join(missing)}，請先執行 `finance-monitor universe-sync`"
            )
        today = now.astimezone(TAIPEI).date()
        quotes: dict[str, Quote] = {}
        for row in rows:
            asset_id = row["id"]
            try:
                quotes[asset_id] = sources[row["source"]].quote(
                    row["source_code"], with_daily=asset_id in regressors
                )
            except (FetchError, FormatError) as exc:
                log.error("隔夜快照 %s（%s %s）失敗：%s", asset_id, row["source"],
                          row["source_code"], exc)  # fmt: skip
                summary.failed[asset_id] = str(exc)

        # 前一個台股交易日：夜盤所屬的交易日與 prices 的最後一天，取較晚的
        candidates = [previous_tw_day(session, today)] + [
            q.session_date for q in quotes.values() if q.session_date and q.session_date < today
        ]
        prev_day = max((d for d in candidates if d), default=None)
        if prev_day is None:
            log.warning("隔夜快照：不知道前一個台股交易日，迴歸變數用來源的前一日收盤")

        values = []
        for asset_id, quote in quotes.items():
            ref = quote.ref_close
            if asset_id in regressors and prev_day is not None:
                ref = (
                    close_before(quote.daily, prev_day)
                    or aligned_ref(session, asset_id, prev_day)
                    or ref
                )
            values.append(
                {
                    "taken_at": now,
                    "asset_id": asset_id,
                    "last_price": quote.last_price,
                    "last_trade_at": quote.last_trade_at,
                    "ref_close": ref,
                }
            )
    if values:
        with write_session(engine) as session, session.begin():
            session.execute(insert(OvernightSnapshot).on_conflict_do_nothing(), values)
    summary.rows = len(values)
    log.info("隔夜快照 %s：%d 筆，失敗 %d 筆", now, summary.rows, len(summary.failed))
    return summary


def daily_snapshot(engine: Engine | None = None) -> SnapshotSummary:
    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    return take_snapshot(engine)
