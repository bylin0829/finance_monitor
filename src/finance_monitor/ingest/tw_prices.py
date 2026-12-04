"""台股日線行情：上市、上櫃個股與兩個大盤指數，寫入 prices；除權息、減資與變更面額
寫入 price_adjustments，再算出 adj_close。

同一個函式負責歷史回補與每日更新：已經有資料的交易日與月份會跳過，所以中斷後重跑
會從斷點繼續。SQLite 只有一個寫入者，每個交易日（上櫃是每檔每月）各自 commit。

adj_close 是「往回調整」的價格：ex_date 以前的收盤價乘上 ref_price / prev_close。
新的除權息出現時，之前所有日期的 adj_close 都會改變，但任兩天之間的報酬率不變，
所以用 adj_close 算報酬不會有前視偏差；只是不能把 adj_close 的「水準」當成當時價格。
"""

import calendar
import logging
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import Engine, func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.clock import taipei_today
from finance_monitor.db.models import Asset, Price, PriceAdjustment
from finance_monitor.db.session import write_session
from finance_monitor.ingest.tw_sources import Adjustment, DailyBar, TpexSource, TwseSource

log = logging.getLogger(__name__)

# 回測 2 年新聞，事件前還要 250 個交易日估敏感度，所以行情從更早開始
DEFAULT_HISTORY_START = date(2023, 1, 1)
TWSE, TPEX = "TWSE", "TPEx"
INDEX_ASSET_IDS = {TWSE: "idx:TAIEX", TPEX: "idx:TPEX"}
# 台股漲跌幅限制 10%；還原後單日超過這個幅度，多半是漏了除權息、減資、面額變更或分割
MAX_DAILY_MOVE = 0.11
# 每日更新時往回重抓幾天，補上前幾次沒抓到的資料與除權息
DAILY_LOOKBACK_DAYS = 10


@dataclass
class UpdateSummary:
    price_rows: int = 0
    adjustments: int = 0
    adj_close_updated: int = 0
    jumps: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Universe:
    stocks: dict[str, dict[str, str]]  # market → {code: asset_id}

    def all_asset_ids(self) -> list[str]:
        ids = [a for codes in self.stocks.values() for a in codes.values()]
        return ids + list(INDEX_ASSET_IDS.values())


# ---------- 對外介面 ----------


def update_tw_prices(
    start: date,
    end: date,
    *,
    engine: Engine,
    force: bool = False,
    twse: TwseSource | None = None,
    tpex: TpexSource | None = None,
    today: date | None = None,
) -> UpdateSummary:
    """抓 [start, end] 的行情與除權息，並重算 adj_close。force=True 時已有的資料也重抓。"""
    today = today or taipei_today()
    end = min(end, today)
    summary = UpdateSummary()
    if start > end:
        return summary
    universe = _load_universe(engine)
    twse = twse or TwseSource()
    tpex = tpex or TpexSource()

    summary.price_rows += _update_twse(engine, twse, universe, start, end, today, force)
    summary.price_rows += _update_tpex(engine, tpex, universe, start, end, force)
    summary.adjustments = _update_adjustments(engine, twse, tpex, universe, start, end)
    summary.adj_close_updated, summary.jumps = recompute_adj_close(
        engine, universe.all_asset_ids(), report_from=start
    )
    _warn_missing_history(engine, universe, start, end)
    log.info(
        "台股行情 %s～%s：寫入 %d 筆行情、%d 筆價格調整，更新 %d 筆 adj_close",
        start,
        end,
        summary.price_rows,
        summary.adjustments,
        summary.adj_close_updated,
    )
    for jump in summary.jumps:
        log.warning(
            "還原後單日漲跌超過 %.0f%%，請確認是否漏了價格調整：%s", MAX_DAILY_MOVE * 100, jump
        )
    return summary


def daily_update(engine: Engine | None = None) -> UpdateSummary:
    """排程用：從最後一個有資料的交易日往回 DAILY_LOOKBACK_DAYS 天更新到今天。"""
    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    with Session(engine) as session:
        last = session.scalar(
            select(func.max(Price.date)).join(Asset).where(Asset.asset_type == "tw_stock")
        )
    if last is None:
        log.warning("尚無台股行情，從 %s 開始完整回補（約需兩小時）", DEFAULT_HISTORY_START)
        start = DEFAULT_HISTORY_START
    else:
        start = last - timedelta(days=DAILY_LOOKBACK_DAYS)
    return update_tw_prices(start, taipei_today(), engine=engine)


# ---------- 股票池 ----------


def _load_universe(engine: Engine) -> _Universe:
    with Session(engine) as session:
        assets = session.scalars(select(Asset).where(Asset.market.in_((TWSE, TPEX)))).all()
    stocks: dict[str, dict[str, str]] = {TWSE: {}, TPEX: {}}
    ids = set()
    for a in assets:
        ids.add(a.id)
        if a.asset_type == "tw_stock":
            stocks[a.market][a.code] = a.id
    missing_index = [i for i in INDEX_ASSET_IDS.values() if i not in ids]
    if not any(stocks.values()) or missing_index:
        raise RuntimeError(
            "assets 表沒有台股股票池或大盤指數，請先執行 `finance-monitor universe-sync`"
        )
    return _Universe(stocks)


# ---------- 寫入行情 ----------


def _months(start: date, end: date) -> list[date]:
    months, m = [], start.replace(day=1)
    while m <= end:
        months.append(m)
        m = (m + timedelta(days=32)).replace(day=1)
    return months


def _month_end(month: date) -> date:
    return month.replace(day=calendar.monthrange(month.year, month.month)[1])


def _weekdays(after: date, through: date) -> set[date]:
    days, d = set(), after + timedelta(days=1)
    while d <= through:
        if d.weekday() < 5:
            days.add(d)
        d += timedelta(days=1)
    return days


def _upsert_bars(session: Session, asset_ids: dict[str, str], bars: list[DailyBar]) -> int:
    rows = [
        {
            "asset_id": asset_ids[b.code],
            "date": b.date,
            "open": b.open,
            "high": b.high,
            "low": b.low,
            "close": b.close,
            "volume": b.volume,
        }
        for b in bars
        if b.code in asset_ids
    ]
    if rows:
        stmt = insert(Price)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["asset_id", "date"],
                set_={c: stmt.excluded[c] for c in ("open", "high", "low", "close", "volume")},
            ),
            rows,
        )
    return len(rows)


def _stored_dates(session: Session, asset_ids: list[str], start: date, end: date) -> set[date]:
    return set(
        session.scalars(
            select(Price.date)
            .distinct()
            .where(Price.asset_id.in_(asset_ids), Price.date.between(start, end))
        )
    )


def _month_already_stored(engine: Engine, asset_ids: list[str], month: date) -> set[date]:
    """這個月已存好的日期；月份可能還不完整時回傳空集合，表示要重抓。

    只看「這個月有資料」不夠：月中抓過一次，月底前的資料就會永遠缺著。所以還要求
    同一批標的在下個月以後也有資料，代表這個月結束後又抓過一次。
    """
    month_end = _month_end(month)
    with Session(engine) as session:
        dates = _stored_dates(session, asset_ids, month, month_end)
        later = session.scalar(
            select(Price.date).where(Price.asset_id.in_(asset_ids), Price.date > month_end).limit(1)
        )
    return dates if later is not None else set()


def _write(engine: Engine, asset_ids: dict[str, str], bars: list[DailyBar]) -> int:
    with write_session(engine) as session, session.begin():
        return _upsert_bars(session, asset_ids, bars)


def _update_twse(
    engine: Engine,
    src: TwseSource,
    universe: _Universe,
    start: date,
    end: date,
    today: date,
    force: bool,
) -> int:
    """上市：用加權指數的月歷史當交易日曆，再逐日抓全市場收盤行情。"""
    codes = universe.stocks[TWSE]
    index_id = INDEX_ASSET_IDS[TWSE]
    written = 0
    for month in _months(start, end):
        month_end = _month_end(month)
        trading_days = set() if force else _month_already_stored(engine, [index_id], month)
        if not trading_days:
            bars = src.index_month(month)
            written += _write(engine, {src.INDEX_CODE: index_id}, bars)
            trading_days = {b.date for b in bars}
        days = {d for d in trading_days if start <= d <= end}
        if month_end >= today:
            # 本月的指數歷史可能還沒更新到今天，其餘平日也試著抓（休市會回空資料）
            last_known = max(trading_days, default=month - timedelta(days=1))
            days |= {d for d in _weekdays(last_known, min(end, month_end)) if d >= start}
        if not force:
            with Session(engine) as session:
                days -= _stored_dates(session, list(codes.values()), start, end)
        for day in sorted(days):
            written += _write(engine, codes, src.daily_quotes(day))
    return written


def _update_tpex(
    engine: Engine,
    src: TpexSource,
    universe: _Universe,
    start: date,
    end: date,
    force: bool,
) -> int:
    """上櫃：指數與個股都按月抓；已經存好的過去月份跳過，本月一律重抓。"""
    index_id = INDEX_ASSET_IDS[TPEX]
    targets = [(src.INDEX_CODE, index_id, src.index_month)] + [
        (code, asset_id, lambda m, c=code: src.stock_month(c, m))
        for code, asset_id in universe.stocks[TPEX].items()
    ]
    written = 0
    for month in _months(start, end):
        for code, asset_id, fetch in targets:
            if not force and _month_already_stored(engine, [asset_id], month):
                continue
            written += _write(engine, {code: asset_id}, fetch(month))
    return written


# ---------- 價格調整：除權息、減資、變更面額 ----------


def _year_chunks(start: date, end: date) -> list[tuple[date, date]]:
    """交易所的查詢區間不宜太長，按年切。"""
    chunks, s = [], start
    while s <= end:
        e = min(end, date(s.year, 12, 31))
        chunks.append((s, e))
        s = e + timedelta(days=1)
    return chunks


def _upsert_adjustments(session: Session, asset_ids: dict[str, str], adjs: list[Adjustment]) -> int:
    rows = [
        {
            "asset_id": asset_ids[a.code],
            "ex_date": a.ex_date,
            "kind": a.kind,
            "prev_close": a.prev_close,
            "ref_price": a.ref_price,
            "source": a.source,
        }
        for a in adjs
        if a.code in asset_ids
    ]
    if rows:
        stmt = insert(PriceAdjustment)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["asset_id", "ex_date", "kind"],
                set_={c: stmt.excluded[c] for c in ("prev_close", "ref_price", "source")},
            ),
            rows,
        )
    return len(rows)


def _update_adjustments(
    engine: Engine,
    twse: TwseSource,
    tpex: TpexSource,
    universe: _Universe,
    start: date,
    end: date,
) -> int:
    written = 0
    for s, e in _year_chunks(start, end):
        for src, market in ((twse, TWSE), (tpex, TPEX)):
            adjs = src.adjustments(s, e)
            with write_session(engine) as session, session.begin():
                written += _upsert_adjustments(session, universe.stocks[market], adjs)
    return written


# ---------- adj_close ----------


def adjusted_closes(
    closes: list[tuple[date, float]], ratios: list[tuple[date, float]]
) -> list[float]:
    """closes 依日期遞增；ratios 是 (ex_date, ref_price / prev_close)。

    每個日期的 adj_close = close × 所有 ex_date 晚於該日的 ratio 連乘。
    """
    pending = sorted(ratios)
    result = [0.0] * len(closes)
    factor = 1.0
    for i in range(len(closes) - 1, -1, -1):
        day, close = closes[i]
        while pending and pending[-1][0] > day:
            factor *= pending.pop()[1]
        result[i] = close * factor
    return result


def recompute_adj_close(
    engine: Engine, asset_ids: list[str], *, report_from: date | None = None
) -> tuple[int, list[str]]:
    """重算 adj_close，只寫入有變動的列。回傳（更新筆數、還原後仍有異常跳動的日期）。"""
    updated, jumps = 0, []
    for asset_id in asset_ids:
        with write_session(engine) as session, session.begin():
            rows = session.execute(
                select(Price.date, Price.close, Price.adj_close)
                .where(Price.asset_id == asset_id)
                .order_by(Price.date)
            ).all()
            if not rows:
                continue
            ratios = [
                (ex_date, ref / prev)
                for ex_date, ref, prev in session.execute(
                    select(
                        PriceAdjustment.ex_date,
                        PriceAdjustment.ref_price,
                        PriceAdjustment.prev_close,
                    ).where(PriceAdjustment.asset_id == asset_id)
                )
            ]
            adjusted = adjusted_closes([(r.date, r.close) for r in rows], ratios)
            changes = [
                {"asset_id": asset_id, "date": r.date, "adj_close": adj}
                for r, adj in zip(rows, adjusted, strict=True)
                if r.adj_close is None or abs(r.adj_close - adj) > 1e-9 * max(1.0, abs(adj))
            ]
            if changes:
                session.execute(update(Price), changes)
            updated += len(changes)
        jumps += _find_jumps(asset_id, [r.date for r in rows], adjusted, report_from)
    return updated, jumps


def _find_jumps(
    asset_id: str, dates: list[date], adjusted: list[float], report_from: date | None
) -> list[str]:
    if not asset_id.startswith("tw:"):
        return []
    found = []
    for i in range(1, len(dates)):
        if report_from and dates[i] < report_from:
            continue
        change = adjusted[i] / adjusted[i - 1] - 1
        if abs(change) > MAX_DAILY_MOVE:
            found.append(f"{asset_id} {dates[i]} {change:+.1%}")
    return found


def _warn_missing_history(engine: Engine, universe: _Universe, start: date, end: date) -> None:
    """跳過已有資料的交易日時，新加入股票池的個股不會被回補，這裡提醒用 --force。"""
    ids = [a for codes in universe.stocks.values() for a in codes.values()]
    with Session(engine) as session:
        with_data = set(
            session.scalars(
                select(Price.asset_id)
                .distinct()
                .where(Price.asset_id.in_(ids), Price.date.between(start, end))
            )
        )
    missing = sorted(set(ids) - with_data)
    if missing:
        log.warning(
            "%s～%s 沒有任何行情（新加入股票池、已下市或代號錯誤？可用 --force 重抓）：%s",
            start,
            end,
            ", ".join(missing),
        )
