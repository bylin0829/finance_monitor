"""因子敏感度估計（spec「因子層」），寫入 factor_exposures（model = factor）。

每檔台股對每個因子各做單變量迴歸：
- 日資料的因子用過去 WINDOW 個台股交易日的日報酬；FREIGHT（SCFI 週資料）用 52 週的週報酬。
- 時間對齊：台股第 t 天的報酬（前一個台股交易日收盤到 t 收盤），對應同一段時間內新出現的
  因子資訊。美國時段的因子（US_SESSION）在台股收盤後才收盤，用「日期早於 t」的最後一筆
  減去「日期早於前一個台股交易日」的最後一筆，也就是前一個美國交易日的變動；遇到美國或
  台灣假日時自然累積，不會重複計算。TWD、CHINA 用同日（日期不晚於 t）。
- 因子變動：US_RATE 用殖利率差（基點），其餘用對數報酬。代理指標方向和因子相反的
  （RISK = −VIX）乘上 PROXY_SIGN，所以存下來的 rho、beta 都以「因子」為準，不是以
  regressor_id 那個指標為準。
- 只存 |t| ≥ T_MIN 的結果（spec：其餘不計）。

版本：每個月最後一個台股交易日（window_end）估一版，只新增不覆蓋。月底後 SETTLE_DAYS 天
才估，等 FRED 的資料補齊（布蘭特原油常晚一週）。回補時一次補齊 2023 年起所有月份；
回測時，事件只能用 window_end + SETTLE_DAYS 早於事件時間的版本（那時才估得出來）。
"""

import logging
import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import Engine, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.clock import TAIPEI, taipei_today, to_utc
from finance_monitor.db.models import Asset, FactorExposure, Price
from finance_monitor.db.session import write_session
from finance_monitor.factors import FACTORS, PROXY_SIGN
from finance_monitor.ingest.tw_prices import INDEX_ASSET_IDS, TWSE

log = logging.getLogger(__name__)

WINDOW = 250  # 台股交易日
MIN_OBS = 200  # 窗口內有效樣本至少這麼多（停牌、新上市的個股會不足）
WEEKLY_WINDOW = 52  # 週
T_MIN = 2.0
SETTLE_DAYS = 10
US_SESSION = frozenset({"US_RATE", "USD", "OIL", "RISK", "US_TECH", "SEMI"})
WEEKLY = frozenset({"FREIGHT"})
LEVEL_DIFF = frozenset({"US_RATE"})  # 用水準差，不用報酬
CALENDAR_ASSET = INDEX_ASSET_IDS[TWSE]  # 有加權指數行情的日子就是台股交易日

Series = list[tuple[date, float]]


@dataclass(frozen=True)
class Estimate:
    rho: float
    beta: float
    t_stat: float
    n: int


def regress(xs: list[float], ys: list[float]) -> Estimate | None:
    """y = a + beta·x 的單變量迴歸。rho 是相關係數，t 是 beta（等同 rho）的 t 值。"""
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    rho = sxy / math.sqrt(sxx * syy)
    rho = max(-1.0, min(1.0, rho))
    t = math.inf if abs(rho) == 1 else rho * math.sqrt((n - 2) / (1 - rho * rho))
    return Estimate(rho=rho, beta=sxy / sxx, t_stat=t, n=n)


def _level_before(series: Series, dates: list[date], day: date, *, strict: bool) -> float | None:
    """series 裡日期早於（strict）或不晚於 day 的最後一筆。dates 是 series 的日期清單。"""
    i = (bisect_left if strict else bisect_right)(dates, day)
    return series[i - 1][1] if i else None


def factor_changes(
    series: Series, tw_dates: list[date], *, lagged: bool, diff: bool, sign: int = 1
) -> list[float | None]:
    """對齊到台股交易日的因子變動，和 tw_dates 等長；第一天與資料不足的日子是 None。"""
    dates = [d for d, _ in series]
    levels = [_level_before(series, dates, t, strict=lagged) for t in tw_dates]
    result: list[float | None] = [None]
    for prev, cur in zip(levels, levels[1:], strict=False):
        if prev is None or cur is None or (not diff and (prev <= 0 or cur <= 0)):
            result.append(None)
        elif diff:
            result.append(sign * (cur - prev) * 100)  # 百分點 → 基點
        else:
            result.append(sign * math.log(cur / prev))
    return result


def stock_returns(series: Series, tw_dates: list[date]) -> list[float | None]:
    """個股日報酬（還原價），和 tw_dates 等長。前一個台股交易日或當天沒有價格（停牌）是 None。"""
    prices = dict(series)
    result: list[float | None] = [None]
    for prev, cur in zip(tw_dates, tw_dates[1:], strict=False):
        p0, p1 = prices.get(prev), prices.get(cur)
        result.append(p1 / p0 - 1 if p0 and p1 else None)
    return result


def weekly_pairs(
    factor: Series, stock: Series, tw_dates: list[date], window_end: date, sign: int = 1
) -> tuple[list[float], list[float]]:
    """週資料因子：相鄰兩期之間的因子對數報酬，對同期間的個股報酬（各取不晚於公布日的
    最後一個台股收盤）。只取 window_end 以前最近 WEEKLY_WINDOW 週。"""
    prices = dict(stock)
    points = [(d, v) for d, v in factor if d <= window_end and v > 0]
    xs, ys = [], []
    for (d0, v0), (d1, v1) in zip(points, points[1:], strict=False):
        i0, i1 = bisect_right(tw_dates, d0), bisect_right(tw_dates, d1)
        p0 = prices.get(tw_dates[i0 - 1]) if i0 else None
        p1 = prices.get(tw_dates[i1 - 1]) if i1 else None
        if p0 and p1:
            xs.append(sign * math.log(v1 / v0))
            ys.append(p1 / p0 - 1)
    return xs[-WEEKLY_WINDOW:], ys[-WEEKLY_WINDOW:]


def month_ends(tw_dates: list[date], *, today: date, history: int = WINDOW) -> list[date]:
    """每月最後一個台股交易日，只取已經過了 SETTLE_DAYS 天、且前面有 history 天歷史的月份。"""
    last: dict[tuple[int, int], date] = {}
    for d in tw_dates:
        last[(d.year, d.month)] = d
    current = (today.year, today.month)
    earliest = tw_dates[history] if len(tw_dates) > history else None
    return [
        d
        for key, d in sorted(last.items())
        if key < current
        and today - d >= timedelta(days=SETTLE_DAYS)
        and earliest is not None
        and d >= earliest
    ]


# ---------- 讀資料與寫入 ----------


def load_series(
    session: Session, asset_ids: list[str], *, adjusted: bool = True
) -> dict[str, Series]:
    """日線收盤；adjusted 時有 adj_close 就用 adj_close（算報酬用），否則一律用未還原收盤價。"""
    rows = session.execute(
        select(Price.asset_id, Price.date, Price.close, Price.adj_close)
        .where(Price.asset_id.in_(asset_ids))
        .order_by(Price.asset_id, Price.date)
    )
    series: dict[str, Series] = defaultdict(list)
    for asset_id, day, close, adj in rows:
        series[asset_id].append((day, adj if adjusted and adj is not None else close))
    return series


@dataclass
class ExposureSummary:
    versions: list[date] = field(default_factory=list)
    rows: int = 0
    skipped_factors: dict[str, str] = field(default_factory=dict)


def estimate_version(
    window_end: date,
    tw_dates: list[date],
    stocks: dict[str, Series],
    factors: dict[str, tuple[str, Series]],
    changes: dict[str, list[float | None]],
    returns: dict[str, list[float | None]],
) -> list[dict]:
    """一個 window_end 的所有顯著結果，回傳要寫入 factor_exposures 的列。"""
    end = bisect_right(tw_dates, window_end)
    start = max(0, end - WINDOW)
    rows = []
    for code, (proxy_id, series) in factors.items():
        sign = PROXY_SIGN.get(code, 1)
        for asset_id, stock in stocks.items():
            if code in WEEKLY:
                xs, ys = weekly_pairs(series, stock, tw_dates, window_end, sign)
                if len(xs) < WEEKLY_WINDOW:
                    continue
            else:
                pairs = [
                    (x, y)
                    for x, y in zip(
                        changes[code][start:end], returns[asset_id][start:end], strict=True
                    )
                    if x is not None and y is not None
                ]
                if len(pairs) < MIN_OBS:
                    continue
                xs, ys = [p[0] for p in pairs], [p[1] for p in pairs]
            est = regress(xs, ys)
            if est is None or abs(est.t_stat) < T_MIN:
                continue
            rows.append(
                {
                    "asset_id": asset_id,
                    "regressor_id": proxy_id,
                    "model": "factor",
                    "rho": est.rho,
                    "beta": est.beta,
                    "t_stat": est.t_stat if math.isfinite(est.t_stat) else 999.0,
                    "n": est.n,
                    "lag_days": 1 if code in US_SESSION else 0,
                    "window_end": window_end,
                }
            )
    return rows


def update_exposures(
    engine: Engine,
    *,
    today: date | None = None,
    progress: Callable[[date, int], None] | None = None,
) -> ExposureSummary:
    """估計所有還沒估過的月份。已經有版本的 window_end 不重算（只新增不覆蓋）。"""
    today = today or taipei_today()
    summary = ExposureSummary()
    proxy_ids = [proxy for _, _, proxy in FACTORS]
    with Session(engine) as session:
        stock_ids = list(
            session.scalars(
                select(Asset.id).where(Asset.asset_type == "tw_stock").order_by(Asset.id)
            )
        )
        series = load_series(session, [CALENDAR_ASSET, *proxy_ids, *stock_ids])
        done = set(
            session.scalars(
                select(FactorExposure.window_end).where(FactorExposure.model == "factor").distinct()
            )
        )
    tw_dates = [d for d, _ in series.get(CALENDAR_ASSET, [])]
    if len(tw_dates) <= WINDOW:
        raise RuntimeError(f"{CALENDAR_ASSET} 只有 {len(tw_dates)} 天行情，先回補台股行情")

    factors: dict[str, tuple[str, Series]] = {}
    for code, _, proxy in FACTORS:
        if not series.get(proxy):
            summary.skipped_factors[code] = f"{proxy} 沒有行情"
            continue
        if code in WEEKLY and len(series[proxy]) <= WEEKLY_WINDOW:
            summary.skipped_factors[code] = (
                f"{proxy} 只有 {len(series[proxy])} 週，需要 {WEEKLY_WINDOW + 1} 週"
            )
            continue
        factors[code] = (proxy, series[proxy])
    changes = {
        code: factor_changes(
            s,
            tw_dates,
            lagged=code in US_SESSION,
            diff=code in LEVEL_DIFF,
            sign=PROXY_SIGN.get(code, 1),
        )
        for code, (_, s) in factors.items()
        if code not in WEEKLY
    }
    stocks = {a: series[a] for a in stock_ids if series.get(a)}
    returns = {a: stock_returns(s, tw_dates) for a, s in stocks.items()}

    for window_end in month_ends(tw_dates, today=today):
        if window_end in done:
            continue
        rows = estimate_version(window_end, tw_dates, stocks, factors, changes, returns)
        if rows:
            with write_session(engine) as session, session.begin():
                session.execute(insert(FactorExposure).on_conflict_do_nothing(), rows)
        summary.versions.append(window_end)
        summary.rows += len(rows)
        log.info("因子敏感度 %s：顯著 %d 筆", window_end, len(rows))
        if progress:
            progress(window_end, len(rows))
    return summary


def usable_window_end(session: Session, model: str, as_of: datetime) -> date | None:
    """as_of 當時已經估好的最新版本：window_end + SETTLE_DAYS 早於 as_of 的台北日期。

    排程在台北早上才估，所以 window_end + SETTLE_DAYS 當天的事件不用那一版（保守）。
    """
    cutoff = to_utc(as_of).astimezone(TAIPEI).date() - timedelta(days=SETTLE_DAYS)
    return session.scalar(
        select(FactorExposure.window_end)
        .where(FactorExposure.model == model, FactorExposure.window_end < cutoff)
        .order_by(FactorExposure.window_end.desc())
        .limit(1)
    )


def exposures_as_of(
    session: Session, asset_id: str, model: str, as_of: datetime
) -> list[FactorExposure]:
    """as_of 當時可以用的那一版裡，asset_id 的所有係數（回測與上線判斷都要經過這裡）。"""
    window_end = usable_window_end(session, model, as_of)
    if window_end is None:
        return []
    return list(
        session.scalars(
            select(FactorExposure).where(
                FactorExposure.asset_id == asset_id,
                FactorExposure.model == model,
                FactorExposure.window_end == window_end,
            )
        )
    )


def daily_update(engine: Engine | None = None) -> ExposureSummary:
    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    return update_exposures(engine)
