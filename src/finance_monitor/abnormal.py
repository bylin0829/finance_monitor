"""異常報酬（spec「驗證方法」）：AR_{s,t} = R_{s,t} − β_s × R_{m,t}。

- R：還原價的日報酬（前一個台股交易日收盤到 t 收盤），停牌日不計。
- R_m：上市個股用「扣除該股本身的加權指數」，上櫃個股用櫃買指數。台積電佔加權指數四成以上，
  直接用加權指數時，它的異常報酬幾乎是在和自己比；產業指數的權重只會更高（spec v0.13）。
  扣除方式：R_m,ex = (R_m − w·R_s,price) / (1 − w)，w 是前一個收盤時的權重，R_s,price 用
  未還原收盤價（加權指數是價格指數，除息時指數也跟著掉）。
- β：t 之前 BETA_WINDOW 個台股交易日（不含 t）的單變量迴歸，有效樣本少於 BETA_MIN_OBS 天的
  日子沒有 AR。每天各自估，所以 AR_t 只用到 t 以前的資料，回測與基準係數共用同一個算法。

權重 w：期交所每天公布最新權重（index_weights），沒有快照的日子用最近一份快照推算：
w_t = w_0 × (P_t / P_0) / (I_t / I_0)。P 是未還原收盤價、I 是加權指數，也就是假設發行股數與
指數除數在兩個日子之間不變。t 之後才有快照時用最早那一份（2026-12 以前的歷史都是這樣），
這會用到之後的股數資訊，但不會用到之後的報酬。

開盤後漂移（回測用，spec「驗證方法」）要第一天「開盤到收盤」的異常報酬：
AR_oc,t = (C_t / O_t − 1) − β_t × M_oc,t，β_t 和 AR_t 是同一個（收盤對收盤估的），M_oc 是大盤
指數的開盤到收盤報酬，上市個股一樣扣除自身（權重用前一個收盤的）。同一天的開盤與收盤都是
未還原價，除權息日的開盤已經是除權息後的價格，不必調整。
"""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from finance_monitor.db.models import IndexWeight, Price
from finance_monitor.exposures import load_series, regress, stock_returns
from finance_monitor.ingest.tw_prices import INDEX_ASSET_IDS, TWSE

BETA_WINDOW = 120
BETA_MIN_OBS = 100

Series = list[tuple[date, float]]


def market_index_id(market: str | None) -> str:
    """個股對應的大盤指數：上櫃用櫃買指數，其餘用加權指數。"""
    return INDEX_ASSET_IDS.get(market or TWSE, INDEX_ASSET_IDS[TWSE])


def projected_weights(
    snapshots: Series, stock_close: Series, index_close: Series, tw_dates: list[date]
) -> list[float]:
    """每個台股交易日收盤時的權重，和 tw_dates 等長。沒有快照（不在成分股）時都是 0。"""
    if not snapshots:
        return [0.0] * len(tw_dates)
    snap_dates = [d for d, _ in snapshots]
    stock, index = dict(stock_close), dict(index_close)
    stock_dates = [d for d, _ in stock_close]
    index_dates = [d for d, _ in index_close]

    def at_or_before(values: dict[date, float], dates: list[date], day: date) -> float | None:
        i = bisect_right(dates, day)
        return values[dates[i - 1]] if i else None

    anchors = []
    for d0, w0 in snapshots:
        p0 = at_or_before(stock, stock_dates, d0)
        i0 = at_or_before(index, index_dates, d0)
        anchors.append((w0, p0, i0))

    result = []
    for t in tw_dates:
        k = max(bisect_right(snap_dates, t) - 1, 0)
        w0, p0, i0 = anchors[k]
        p, i = stock.get(t), index.get(t)
        if not (p0 and i0 and p and i):
            result.append(w0)
        else:
            result.append(min(max(w0 * (p / p0) / (i / i0), 0.0), 0.99))
    return result


def exclude_stock(
    market: list[float | None], stock_price_returns: list[float | None], weights: list[float]
) -> list[float | None]:
    """扣除個股本身後的大盤報酬。第 t 天用第 t−1 天收盤時的權重；個股停牌時大盤照原值。"""
    result: list[float | None] = [market[0] if market else None]
    for t in range(1, len(market)):
        m, s, w = market[t], stock_price_returns[t], weights[t - 1]
        if m is None:
            result.append(None)
        elif s is None or w == 0:
            result.append(m)
        else:
            result.append((m - w * s) / (1 - w))
    return result


def abnormal_returns(stock: list[float | None], market: list[float | None]) -> list[float | None]:
    """和 stock、market（都對齊到台股交易日）等長的 AR；資料不足的日子是 None。
    market 是這檔個股用的大盤報酬（上市個股先經過 exclude_stock）。"""
    return abnormal_with_beta(stock, market)[0]


def abnormal_with_beta(
    stock: list[float | None], market: list[float | None]
) -> tuple[list[float | None], list[float | None]]:
    """(AR, 每天用的 β)。β 是 t 之前 BETA_WINDOW 天估的，資料不足的日子兩者都是 None。"""
    result: list[float | None] = [None] * len(stock)
    betas: list[float | None] = [None] * len(stock)
    for t in range(BETA_WINDOW, len(stock)):
        if stock[t] is None or market[t] is None:
            continue
        pairs = [
            (m, s)
            for s, m in zip(stock[t - BETA_WINDOW : t], market[t - BETA_WINDOW : t], strict=True)
            if s is not None and m is not None
        ]
        if len(pairs) < BETA_MIN_OBS:
            continue
        est = regress([m for m, _ in pairs], [s for _, s in pairs])
        if est is None:
            continue
        result[t] = stock[t] - est.beta * market[t]
        betas[t] = est.beta
    return result, betas


def intraday_returns(
    closes: Series, opens: dict[date, float], tw_dates: list[date]
) -> list[float | None]:
    """每個台股交易日開盤到收盤的報酬（未還原價），和 tw_dates 等長。"""
    close = dict(closes)
    result: list[float | None] = []
    for d in tw_dates:
        o, c = opens.get(d), close.get(d)
        result.append(c / o - 1 if o and c else None)
    return result


@dataclass(frozen=True)
class StockReturns:
    returns: dict[str, list[float | None]]  # 還原價日報酬
    abnormal: dict[str, list[float | None]]
    # 開盤到收盤的異常報酬（with_open 時才有）
    open_abnormal: dict[str, list[float | None]] = field(default_factory=dict)


def load_opens(session: Session, asset_ids: list[str]) -> dict[str, dict[date, float]]:
    opens: dict[str, dict[date, float]] = defaultdict(dict)
    for asset_id, day, value in session.execute(
        select(Price.asset_id, Price.date, Price.open).where(
            Price.asset_id.in_(asset_ids), Price.open.is_not(None)
        )
    ):
        opens[asset_id][day] = value
    return opens


def load_abnormal_returns(
    session: Session,
    stocks: dict[str, str | None],
    tw_dates: list[date],
    *,
    with_open: bool = False,
) -> StockReturns:
    """stocks 是 asset_id → 市場（TWSE／TPEx）。回傳對齊到 tw_dates 的報酬與異常報酬；
    沒有行情的個股不在結果裡。with_open 時另外算開盤到收盤的異常報酬（開盤後漂移用）。"""
    taiex = INDEX_ASSET_IDS[TWSE]
    indexes = sorted({market_index_id(m) for m in stocks.values()} | {taiex})
    adjusted = load_series(session, [*indexes, *stocks])
    prices = load_series(session, [*indexes, *stocks], adjusted=False)
    snapshots: dict[str, list[tuple[date, float]]] = defaultdict(list)
    for asset_id, day, weight in session.execute(
        select(IndexWeight.asset_id, IndexWeight.date, IndexWeight.weight)
        .where(IndexWeight.index_id == taiex)
        .order_by(IndexWeight.asset_id, IndexWeight.date)
    ):
        snapshots[asset_id].append((day, weight))

    index_returns = {i: stock_returns(adjusted.get(i, []), tw_dates) for i in indexes}
    opens = load_opens(session, [*indexes, *stocks]) if with_open else {}
    index_intraday = {
        i: intraday_returns(prices.get(i, []), opens.get(i, {}), tw_dates) for i in indexes
    }
    returns, abnormal, open_abnormal = {}, {}, {}
    for asset_id, market in stocks.items():
        if not adjusted.get(asset_id):
            continue
        r = stock_returns(adjusted[asset_id], tw_dates)
        index_id = market_index_id(market)
        m, m_oc = index_returns[index_id], index_intraday[index_id]
        s_oc = intraday_returns(prices[asset_id], opens.get(asset_id, {}), tw_dates)
        if index_id == taiex:
            weights = projected_weights(
                snapshots.get(asset_id, []), prices[asset_id], prices.get(taiex, []), tw_dates
            )
            m = exclude_stock(m, stock_returns(prices[asset_id], tw_dates), weights)
            if with_open:
                m_oc = exclude_stock(m_oc, s_oc, weights)
        returns[asset_id] = r
        abnormal[asset_id], betas = abnormal_with_beta(r, m)
        if with_open:
            open_abnormal[asset_id] = [
                s - b * mk if s is not None and b is not None and mk is not None else None
                for s, b, mk in zip(s_oc, betas, m_oc, strict=True)
            ]
    return StockReturns(returns, abnormal, open_abnormal)
