"""外資籌碼觀察（spec「外資籌碼觀察」v0.26）：買賣超排行與「布局候選」。

資料是全市場上市櫃普通股（ingest/chips.py）。「外資」指外資及陸資，不含外資自營商。

**布局候選**（綜合訊號，2026-12-09 決定，門檻在 Rules）：看最近 window 個交易日，

1. 持續買超：買超的天數 ≥ min_buy_days（必要）
2. 買超量明顯：累積買超 ≥ 同期成交量的 min_net_pct
3. 持股比率上升：外資持股比率上升 ≥ min_ratio_change
4. 股價還沒反映：同期報酬減同市場個股的平均報酬 ≤ max_excess_return（必要）
5. 低調：進入當日外資買超金額前 top_n 名的天數 ≤ max_top_days

兩個必要條件都成立、而且五項中至少 min_conditions 項成立，才列為候選；依成立的項數、再依
累積買超占成交量的比例排序。另外排除成交太少（日均成交金額 < min_avg_value）或資料不齊的個股。

門檻是事先訂的，沒有用歷史資料調過；要調整先跑 `foreign-eval`，而且只能依校正期（前 70%）挑選。
這只是觀察工具，不進入新聞事件的判斷與信心度。
"""

from dataclasses import dataclass, field
from datetime import date

import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from finance_monitor.db.models import (
    Asset,
    ChipFetch,
    ForeignHolding,
    InstitutionalFlow,
    MarketQuote,
    TwStock,
)

# 台股漲跌幅限制 10%；日報酬超過這個幅度多半是新上市（前 5 天不設限）或參考價有問題，不計入
MAX_DAILY_MOVE = 0.11
SHARES_PER_LOT = 1000  # 1 張 = 1,000 股


@dataclass(frozen=True)
class Rules:
    window: int = 20
    min_buy_days: int = 13
    min_net_pct: float = 0.05
    min_ratio_change: float = 0.005  # 0.5 個百分點
    max_excess_return: float = 0.05
    top_n: int = 30
    max_top_days: int = 2
    min_avg_value: float = 10_000_000  # 日均成交金額 1,000 萬元
    min_conditions: int = 4


RULES = Rules()

CONDITIONS = {
    "buy_days": "持續買超",
    "net_pct": "買超量明顯",
    "ratio": "持股比率上升",
    "flat": "股價還沒反映",
    "quiet": "低調",
}
REQUIRED = ("buy_days", "flat")


# ---------- 資料 ----------


@dataclass
class Panel:
    """寬表：index 是交易日，columns 是股票代號。"""

    stocks: pd.DataFrame  # index 代號；name、market
    close: pd.DataFrame
    open: pd.DataFrame
    ret: pd.DataFrame  # 日報酬（以參考價計算，已扣除除權息）
    volume: pd.DataFrame
    value: pd.DataFrame
    net: pd.DataFrame  # 外資買賣超股數；當天抓過買賣超但沒列出的個股是 0，沒抓到的日子是 NaN
    trust: pd.DataFrame  # 投信買賣超股數
    ratio: pd.DataFrame  # 外資持股比率（0–1），往前補最多 2 天（持股比買賣超晚公布）

    @property
    def dates(self) -> list[date]:
        return list(self.close.index)

    def market_columns(self, market: str) -> pd.Index:
        codes = self.stocks.index[self.stocks["market"] == market]
        return self.close.columns.intersection(codes)


def _wide(rows, columns: list[str]) -> dict[str, pd.DataFrame]:
    df = pd.DataFrame(rows, columns=["date", "code", *columns])
    if df.empty:
        return {c: pd.DataFrame(dtype=float) for c in columns}
    return {c: df.pivot(index="date", columns="code", values=c).astype(float) for c in columns}


def trading_days(
    session: Session, *, end: date | None = None, limit: int | None = None
) -> list[date]:
    stmt = select(MarketQuote.date).distinct().order_by(MarketQuote.date.desc())
    if end:
        stmt = stmt.where(MarketQuote.date <= end)
    if limit:
        stmt = stmt.limit(limit)
    return sorted(session.scalars(stmt))


def load_panel(session: Session, start: date | None = None, end: date | None = None) -> Panel:
    def between(model):
        conds = []
        if start:
            conds.append(model.date >= start)
        if end:
            conds.append(model.date <= end)
        return conds

    stocks = pd.DataFrame(
        session.execute(select(TwStock.code, TwStock.name, TwStock.market)).all(),
        columns=["code", "name", "market"],
    ).set_index("code")
    q = _wide(
        session.execute(
            select(
                MarketQuote.date, MarketQuote.code, MarketQuote.close, MarketQuote.open,
                MarketQuote.ref_price, MarketQuote.next_ref, MarketQuote.volume, MarketQuote.value,
            ).where(*between(MarketQuote))
        ).all(),
        ["close", "open", "ref_price", "next_ref", "volume", "value"],
    )  # fmt: skip
    close = q["close"].sort_index()
    index, columns = close.index, close.columns

    def align(df: pd.DataFrame) -> pd.DataFrame:
        return df.reindex(index=index, columns=columns)

    ref = align(q["ref_price"]).fillna(align(q["next_ref"]).shift(1))
    ret = close / ref - 1
    ret = ret.where(ret.abs() <= MAX_DAILY_MOVE)

    f = _wide(
        session.execute(
            select(
                InstitutionalFlow.date, InstitutionalFlow.code, InstitutionalFlow.foreign_net,
                InstitutionalFlow.trust_net,
            ).where(*between(InstitutionalFlow))
        ).all(),
        ["foreign_net", "trust_net"],
    )  # fmt: skip
    fetched = pd.DataFrame(
        session.execute(
            select(ChipFetch.source, ChipFetch.date).where(
                ChipFetch.source.like("%_flows"), ChipFetch.rows > 0, *between(ChipFetch)
            )
        ).all(),
        columns=["source", "date"],
    )
    net, trust = align(f["foreign_net"]).fillna(0.0), align(f["trust_net"]).fillna(0.0)
    for market in stocks["market"].unique():
        cols = columns.intersection(stocks.index[stocks["market"] == market])
        days = set(fetched.loc[fetched["source"] == f"{market.lower()}_flows", "date"])
        missing = [d for d in index if d not in days]
        net.loc[missing, cols] = np.nan
        trust.loc[missing, cols] = np.nan

    h = _wide(
        session.execute(
            select(ForeignHolding.date, ForeignHolding.code, ForeignHolding.foreign_ratio).where(
                *between(ForeignHolding)
            )
        ).all(),
        ["foreign_ratio"],
    )
    ratio = align(h["foreign_ratio"]).ffill(limit=2)
    return Panel(
        stocks=stocks,
        close=close,
        open=align(q["open"]),
        ret=ret,
        volume=align(q["volume"]),
        value=align(q["value"]),
        net=net,
        trust=trust,
        ratio=ratio,
    )


def recent_panel(session: Session, days: int, end: date | None = None) -> Panel:
    dates = trading_days(session, end=end, limit=days)
    if not dates:
        return load_panel(session, start=date.max)
    return load_panel(session, start=dates[0], end=dates[-1])


# ---------- 布局訊號 ----------


@dataclass
class Features:
    """每個交易日 × 每檔個股的指標與條件（寬表）。live 與歷史驗證用同一份計算。"""

    rules: Rules
    values: dict[str, pd.DataFrame]
    conditions: dict[str, pd.DataFrame]
    eligible: pd.DataFrame
    met: pd.DataFrame  # 成立的條件數
    candidate: pd.DataFrame


def _cumulative(ret: pd.DataFrame, window: int) -> pd.DataFrame:
    """window 日累積報酬；缺超過 2 天的是 NaN。"""
    return np.expm1(np.log1p(ret).rolling(window, min_periods=window - 2).sum())


def market_relative(panel: Panel, df: pd.DataFrame) -> pd.DataFrame:
    """減去同一天、同市場所有個股的平均（等權重）：相當於和「隨機挑一檔同市場個股」比較。"""
    out = df.copy()
    for market in panel.stocks["market"].unique():
        cols = panel.market_columns(market)
        if len(cols):
            out[cols] = df[cols].sub(df[cols].mean(axis=1), axis=0)
    return out


def compute_features(panel: Panel, rules: Rules = RULES) -> Features:
    w = rules.window
    net, volume = panel.net, panel.volume.fillna(0.0)
    buy_days = (net > 0).rolling(w).sum()
    net_sum = net.rolling(w, min_periods=w - 2).sum()
    vol_sum = volume.rolling(w).sum()
    net_pct = net_sum / vol_sum.where(vol_sum > 0)
    ratio_from = panel.ratio.shift(w)
    ratio_change = panel.ratio - ratio_from
    cumret = _cumulative(panel.ret, w)
    excess = market_relative(panel, cumret)
    buy_value = (net * panel.close).where(net > 0)
    top = buy_value.rank(axis=1, ascending=False, method="first") <= rules.top_n
    top_days = top.rolling(w).sum()
    avg_value = panel.value.rolling(w, min_periods=1).mean()

    conditions = {
        "buy_days": buy_days >= rules.min_buy_days,
        "net_pct": net_pct >= rules.min_net_pct,
        "ratio": ratio_change >= rules.min_ratio_change,
        "flat": excess <= rules.max_excess_return,
        "quiet": top_days <= rules.max_top_days,
    }
    eligible = (
        (avg_value >= rules.min_avg_value)
        & (panel.close.notna().rolling(w).sum() >= w - 2)
        & (net.notna().rolling(w).sum() >= w - 2)
    )
    met = sum(c.astype(int) for c in conditions.values())
    candidate = eligible & (met >= rules.min_conditions)
    for key in REQUIRED:
        candidate &= conditions[key]
    values = {
        "buy_days": buy_days,
        "net_sum": net_sum,
        "net_pct": net_pct,
        "ratio": panel.ratio,
        "ratio_from": ratio_from,
        "ratio_change": ratio_change,
        "cumret": cumret,
        "excess": excess,
        "top_days": top_days,
        "avg_value": avg_value,
    }
    return Features(rules, values, conditions, eligible, met, candidate)


@dataclass
class Condition:
    key: str
    label: str
    met: bool
    required: bool
    detail: str


@dataclass
class Signal:
    code: str
    name: str
    market: str
    day: date
    candidate: bool
    met: int
    eligible: bool
    net_sum: float  # 股
    net_pct: float | None
    conditions: list[Condition] = field(default_factory=list)


def _num(v) -> float | None:
    return None if v is None or pd.isna(v) else float(v)


def _detail(key: str, v: dict[str, float | None], rules: Rules) -> str:
    w = rules.window
    match key:
        case "buy_days":
            return f"{w} 個交易日中 {v['buy_days'] or 0:.0f} 天買超（門檻 {rules.min_buy_days} 天）"
        case "net_pct":
            if v["net_sum"] is None:
                return "資料不足"
            pct = "—" if v["net_pct"] is None else f"{v['net_pct']:.1%}"
            return (
                f"累積買超 {v['net_sum'] / SHARES_PER_LOT:,.0f} 張，占同期成交量 {pct}"
                f"（門檻 {rules.min_net_pct:.0%}）"
            )
        case "ratio":
            if v["ratio"] is None or v["ratio_from"] is None:
                return "持股比率資料不足"
            return (
                f"外資持股比率 {v['ratio_from']:.2%} → {v['ratio']:.2%}"
                f"（{(v['ratio_change'] or 0) * 100:+.2f} 個百分點，門檻 "
                f"+{rules.min_ratio_change * 100:.1f}）"
            )
        case "flat":
            if v["cumret"] is None or v["excess"] is None:
                return "報酬資料不足"
            return (
                f"{w} 日報酬 {v['cumret']:+.1%}，比同市場平均 {v['excess']:+.1%}"
                f"（門檻 ≤ {rules.max_excess_return:+.0%}）"
            )
        case "quiet":
            return (
                f"{v['top_days'] or 0:.0f} 天進入當日外資買超金額前 {rules.top_n} 名"
                f"（門檻 ≤ {rules.max_top_days} 天）"
            )
    raise ValueError(key)


def signal_of(features: Features, panel: Panel, day: date, code: str) -> Signal | None:
    if code not in features.candidate.columns or day not in features.candidate.index:
        return None
    v = {k: _num(df.at[day, code]) for k, df in features.values.items()}
    conditions = [
        Condition(
            key,
            label,
            bool(features.conditions[key].at[day, code]),
            key in REQUIRED,
            _detail(key, v, features.rules),
        )
        for key, label in CONDITIONS.items()
    ]
    stock = panel.stocks.loc[code] if code in panel.stocks.index else None
    return Signal(
        code=code,
        name=str(stock["name"]) if stock is not None else code,
        market=str(stock["market"]) if stock is not None else "",
        day=day,
        candidate=bool(features.candidate.at[day, code]),
        met=int(features.met.at[day, code]),
        eligible=bool(features.eligible.at[day, code]),
        net_sum=v["net_sum"] or 0.0,
        net_pct=v["net_pct"],
        conditions=conditions,
    )


def candidates(
    features: Features, panel: Panel, day: date, market: str | None = None
) -> list[Signal]:
    row = features.candidate.loc[day]
    codes = [c for c in row.index[row.to_numpy(dtype=bool)]]
    signals = [s for c in codes if (s := signal_of(features, panel, day, c))]
    if market:
        signals = [s for s in signals if s.market == market]
    return sorted(signals, key=lambda s: (-s.met, -(s.net_pct or 0), s.code))


def signal_day(features: Features) -> date | None:
    """最近一個有買賣超的交易日（兩個市場都還沒公布的今天不算）。"""
    rows = features.values["net_sum"].notna().any(axis=1)
    days = list(rows.index[rows.to_numpy(dtype=bool)])
    return days[-1] if days else None


# ---------- 排行 ----------


@dataclass
class RankRow:
    code: str
    name: str
    market: str
    net: float  # 股
    net_value: float  # 元，逐日買賣超股數 × 收盤價
    trust_net: float
    net_pct: float | None  # 占同期成交量
    ratio: float | None
    ratio_change: float | None
    ret: float | None  # 同期報酬
    close: float | None


def ranking(
    panel: Panel,
    day: date,
    days: int,
    *,
    side: str = "buy",
    market: str | None = None,
    limit: int = 50,
) -> list[RankRow]:
    """day 以前 days 個交易日的外資買賣超，依金額排序（side = buy 取買超最多、sell 取賣超最多）。"""
    idx = panel.close.index
    if day not in idx:
        return []
    end = idx.get_loc(day)
    rows = idx[max(0, end - days + 1) : end + 1]
    net = panel.net.loc[rows]
    if net.isna().all(axis=None):
        return []
    net_sum = net.sum(min_count=1)
    value = (net * panel.close.loc[rows]).sum(min_count=1)
    volume = panel.volume.loc[rows].sum()
    ratio_now = panel.ratio.loc[day]
    before = idx[end - days] if end - days >= 0 else None
    ratio_change = ratio_now - panel.ratio.loc[before] if before is not None else None
    ret = np.expm1(np.log1p(panel.ret.loc[rows]).sum(min_count=1))
    trust = panel.trust.loc[rows].sum(min_count=1)
    df = pd.DataFrame({"net": net_sum, "value": value})
    df = df[df["value"] > 0] if side == "buy" else df[df["value"] < 0]
    if market:
        df = df[df.index.isin(panel.market_columns(market))]
    df = df.sort_values("value", ascending=side != "buy").head(limit)
    result = []
    for code, r in df.iterrows():
        stock = panel.stocks.loc[code]
        result.append(
            RankRow(
                code=str(code),
                name=str(stock["name"]),
                market=str(stock["market"]),
                net=float(r["net"]),
                net_value=float(r["value"]),
                trust_net=_num(trust.get(code)) or 0.0,
                net_pct=_num(r["net"] / volume[code]) if volume.get(code) else None,
                ratio=_num(ratio_now.get(code)),
                ratio_change=_num(ratio_change.get(code)) if ratio_change is not None else None,
                ret=_num(ret.get(code)),
                close=_num(panel.close.at[day, code]),
            )
        )
    return result


def asset_ids(session: Session) -> dict[str, str]:
    """股票池裡的個股：代號 → asset_id（畫面連到個股頁用）。"""
    return dict(
        session.execute(select(Asset.code, Asset.id).where(Asset.asset_type == "tw_stock")).all()
    )
