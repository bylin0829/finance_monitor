"""外資布局訊號的歷史驗證（spec「外資籌碼觀察」v0.26）。

每個交易日 t 用 t 當天收盤後公布的資料（和畫面相同的 compute_features）挑出各組個股，看之後的報酬：

- 進場點是 t+1 的開盤價（籌碼資料 t 晚上才公布），持有到 t+h 的收盤價。報酬以參考價計算，
  已扣除除權息。
- 超額報酬 = 個股報酬 − 同一天、同市場所有個股的平均報酬，等於和「隨機挑一檔同市場個股」比較。
- 勝率要和隨機基準比：同一天同市場打敗平均的個股比例（報酬分布右偏，通常不到 50%）。
- t 值以天為單位（同一天的個股會一起漲跌）。持有 h 天的樣本在相鄰的日子會重疊，t 值會高估，
  所以另外列「不重疊」的 t 值（每 h 天取一天）。
- 前 70% 的訊號日是校正期、後 30% 是驗證期；要調整門檻只能依校正期挑選。

比較的組別：布局候選、20 日外資買超金額前 30 名（高調買進）、前 30 名賣超、持續買超但股價已經
漲上去（布局候選的反面）。

組間差（v0.27）：同一天兩組平均超額報酬相減，再對天數做 t 檢定。買超、賣超前 30 名都偏大型股，
和等權的同市場平均比會混入大小型股的差異；兩組相減可以扣掉大部分，比較看得出外資方向本身的資訊。
"""

import csv
import math
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from finance_monitor.clock import TAIPEI, utc_now
from finance_monitor.config import ROOT
from finance_monitor.foreign_flows import (
    RULES,
    Features,
    Panel,
    Rules,
    compute_features,
    load_panel,
    market_relative,
)

HORIZONS = (5, 20)
CALIBRATION_SHARE = 0.7
TOP_N = 30
OUTPUT_DIR = ROOT / "eval" / "foreign"
GROUPS = {
    "candidate": "布局候選",
    "top_buy": f"20 日買超金額前 {TOP_N} 名",
    "top_sell": f"20 日賣超金額前 {TOP_N} 名",
    "rallied": "持續買超但股價已漲",
}
# 組間差：（前一組 − 後一組）的逐日平均超額報酬
SPREADS = (("top_buy", "top_sell"), ("candidate", "rallied"))


def forward_returns(panel: Panel, horizon: int) -> pd.DataFrame:
    """第 t 列：t+1 開盤 → t+horizon 收盤的報酬。"""
    intraday = panel.close / panel.open.where(panel.open > 0) - 1
    intraday = intraday.where(intraday.abs() <= 0.2)
    total = np.log1p(intraday.shift(-1))
    if horizon > 1:
        later = np.log1p(panel.ret).rolling(horizon - 1).sum().shift(-horizon)
        total = total + later
    return np.expm1(total)


def group_masks(panel: Panel, features: Features) -> dict[str, pd.DataFrame]:
    w = features.rules.window
    value = (panel.net * panel.close).rolling(w, min_periods=w - 2).sum()
    eligible = features.eligible
    ranked_buy = value.where(eligible & (value > 0)).rank(axis=1, ascending=False)
    ranked_sell = value.where(eligible & (value < 0)).rank(axis=1, ascending=True)
    return {
        "candidate": features.candidate,
        "top_buy": ranked_buy <= TOP_N,
        "top_sell": ranked_sell <= TOP_N,
        "rallied": eligible & features.conditions["buy_days"] & ~features.conditions["flat"],
    }


@dataclass
class Stats:
    days: int
    samples: int
    mean_excess: float | None  # 逐日平均超額報酬的平均
    t: float | None
    t_nonoverlap: float | None
    hit: float | None  # 超額報酬 > 0 的比例
    chance: float | None  # 隨機基準

    @property
    def lift(self) -> float | None:
        return None if self.hit is None or self.chance is None else self.hit - self.chance


def _t(values: pd.Series) -> float | None:
    values = values.dropna()
    if len(values) < 3 or values.std(ddof=1) == 0:
        return None
    return float(values.mean() / (values.std(ddof=1) / math.sqrt(len(values))))


def _masked(mask: pd.DataFrame, excess: pd.DataFrame, days: list) -> pd.DataFrame:
    m = mask.loc[days].fillna(False).astype(bool) & excess.loc[days].notna()
    return excess.loc[days].where(m)


@dataclass
class Spread:
    days: int
    mean: float | None  # 逐日差的平均
    t: float | None
    t_nonoverlap: float | None
    positive: float | None  # 差為正的天數比例


def spread_of(
    a: pd.DataFrame, b: pd.DataFrame, excess: pd.DataFrame, days: list, horizon: int
) -> Spread:
    diff = (_masked(a, excess, days).mean(axis=1) - _masked(b, excess, days).mean(axis=1)).dropna()
    if diff.empty:
        return Spread(0, None, None, None, None)
    return Spread(
        days=len(diff),
        mean=float(diff.mean()),
        t=_t(diff),
        t_nonoverlap=_t(diff.iloc[::horizon]),
        positive=float((diff > 0).mean()),
    )


def summarize(
    mask: pd.DataFrame, excess: pd.DataFrame, beat: pd.DataFrame, days: list, horizon: int
) -> Stats:
    m = mask.loc[days].fillna(False).astype(bool) & excess.loc[days].notna()
    x = excess.loc[days].where(m)
    daily = x.mean(axis=1).dropna()
    n = int(m.to_numpy().sum())
    if not n:
        return Stats(0, 0, None, None, None, None, None)
    hits = (x > 0).where(m).sum().sum()
    chance = beat.loc[days].where(m).sum().sum()
    return Stats(
        days=len(daily),
        samples=n,
        mean_excess=float(daily.mean()),
        t=_t(daily),
        t_nonoverlap=_t(daily.iloc[::horizon]),
        hit=float(hits / n),
        chance=float(chance / n),
    )


@dataclass
class EvalResult:
    period: tuple[date, date]
    split: date
    signal_days: int
    stats: dict[tuple[str, int, str], Stats]  # (組別, 持有天數, 全期／校正期／驗證期)
    samples: list[tuple[date, str, str, int, float]]
    rules: Rules
    spreads: dict[tuple[tuple[str, str], int, str], Spread] = field(default_factory=dict)


def evaluate(panel: Panel, rules: Rules = RULES) -> EvalResult:
    features = compute_features(panel, rules)
    masks = group_masks(panel, features)
    signal_days = [d for d in panel.dates if features.eligible.loc[d].any()]
    stats: dict[tuple[str, int, str], Stats] = {}
    spreads: dict[tuple[tuple[str, str], int, str], Spread] = {}
    samples: list[tuple[date, str, str, int, float]] = []
    split = date.min
    for h in HORIZONS:
        fwd = forward_returns(panel, h)
        excess = market_relative(panel, fwd)
        beat = (excess > 0).astype(float).where(excess.notna())
        # 同一天同市場打敗平均的比例，填回每一格當作隨機基準
        chance = beat.copy()
        for market in panel.stocks["market"].unique():
            cols = panel.market_columns(market)
            frac = beat[cols].mean(axis=1)
            chance[cols] = np.broadcast_to(frac.to_numpy()[:, None], (len(frac), len(cols)))
        days = [d for d in signal_days if excess.loc[d].notna().any()]
        if not days:
            continue
        cut = max(1, int(len(days) * CALIBRATION_SHARE))
        if h == HORIZONS[0]:
            split = days[min(cut, len(days) - 1)]
        periods = {"all": days, "calibration": days[:cut], "validation": days[cut:]}
        for group, mask in masks.items():
            for name, ds in periods.items():
                stats[(group, h, name)] = summarize(mask, excess, chance, ds, h)
            m = mask.loc[days].fillna(False).astype(bool) & excess.loc[days].notna()
            stacked = excess.loc[days].where(m).stack().dropna()
            samples += [(d, c, group, h, float(v)) for (d, c), v in stacked.items()]
        for a, b in SPREADS:
            for name, ds in periods.items():
                spreads[((a, b), h, name)] = spread_of(masks[a], masks[b], excess, ds, h)
    return EvalResult(
        period=(panel.dates[0], panel.dates[-1]) if panel.dates else (date.min, date.min),
        split=split,
        signal_days=len(signal_days),
        stats=stats,
        samples=samples,
        rules=rules,
        spreads=spreads,
    )


def _pct(v: float | None, digits: int = 1) -> str:
    return "—" if v is None else f"{v * 100:+.{digits}f}%"


def _rate(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.1f}%"


def _num(v: float | None) -> str:
    return "—" if v is None else f"{v:+.1f}"


def render(result: EvalResult, now: datetime | None = None) -> str:
    now = (now or utc_now()).astimezone(TAIPEI)
    r = result.rules
    lines = [
        "# 外資布局訊號的歷史驗證",
        "",
        f"- 執行時間：{now:%Y-%m-%d %H:%M}（台北）",
        f"- 資料期間：{result.period[0]} ～ {result.period[1]}；"
        f"有訊號的交易日 {result.signal_days} 天",
        f"- 校正期／驗證期分界（訊號日的前 70% ／後 30%，以 {HORIZONS[0]} 日持有為準）："
        f"{result.split}",
        f"- 門檻：{r.window} 日內買超 ≥ {r.min_buy_days} 天、"
        f"累積買超 ≥ 成交量 {r.min_net_pct:.0%}、"
        f"持股比率 +{r.min_ratio_change * 100:.1f} 個百分點、"
        f"超額報酬 ≤ {r.max_excess_return:+.0%}、"
        f"上買超前 {r.top_n} 名 ≤ {r.max_top_days} 天、日均成交金額 ≥ "
        f"{r.min_avg_value / 1e6:,.0f} 百萬元；至少 {r.min_conditions} 項（事先訂的，沒有調過）",
        "- 報酬：訊號日隔天開盤進場，持有到第 h 個交易日收盤；超額報酬是減去同市場所有個股的平均。",
        "- 勝率要和隨機基準比（同一天同市場打敗平均的個股比例）；t 值以天為單位，"
        "持有期重疊會高估，另列不重疊（每 h 天取一天）的 t 值。",
        "",
    ]
    names = {"all": "全期", "calibration": "校正期", "validation": "驗證期"}
    for h in HORIZONS:
        lines += [
            f"## 持有 {h} 日",
            "",
            "| 組別 | 期間 | 天數 | 樣本 | 平均超額報酬 | t | 不重疊 t | 勝率 | 隨機基準 | 差 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for group, label in GROUPS.items():
            for period, pname in names.items():
                s = result.stats.get((group, h, period))
                if s is None or not s.samples:
                    lines.append(f"| {label} | {pname} | 0 | 0 | — | — | — | — | — | — |")
                    continue
                lines.append(
                    f"| {label} | {pname} | {s.days} | {s.samples} | {_pct(s.mean_excess, 2)} | "
                    f"{_num(s.t)} | {_num(s.t_nonoverlap)} | {_rate(s.hit)} | "
                    f"{_rate(s.chance)} | {_pct(s.lift)} |"
                )
        lines.append("")
    lines += [
        "## 組間差",
        "",
        "同一天兩組平均超額報酬相減，再對天數做 t 檢定。",
        "",
        "| 持有 | 比較 | 期間 | 天數 | 平均差 | t | 不重疊 t | 差為正的天數 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for h in HORIZONS:
        for a, b in SPREADS:
            for period, pname in names.items():
                sp = result.spreads.get(((a, b), h, period))
                if sp is None or not sp.days:
                    continue
                lines.append(
                    f"| {h} 日 | {GROUPS[a]} − {GROUPS[b]} | {pname} | {sp.days} | "
                    f"{_pct(sp.mean, 2)} | {_num(sp.t)} | {_num(sp.t_nonoverlap)} | "
                    f"{_rate(sp.positive)} |"
                )
    lines += [
        "",
        "## 怎麼讀",
        "",
        "- 布局候選的平均超額報酬要是正的、勝率要高於隨機基準，而且校正期與驗證期一致，"
        "才算這個訊號有用。|t| 大約要到 2 以上才不像運氣；"
        "樣本天數少時（例如只有 6 個月資料）結論要保守。",
        "- 和「買超前 30 名」比較，看「低調的持續買超」是否比「高調的大買」更有後續；"
        "和「持續買超但股價已漲」比較，看「股價還沒反映」這個條件是否有用。",
        "- 買超、賣超前 30 名都偏大型股，兩組都高於同市場的等權平均時，多半是大型股表現較好，"
        "不是外資方向的資訊；看兩組的差。",
        "",
    ]
    return "\n".join(lines)


def run(engine: Engine, rules: Rules = RULES, output_dir: Path = OUTPUT_DIR) -> Path:
    with Session(engine) as session:
        panel = load_panel(session)
    if len(panel.dates) < rules.window * 2:
        raise RuntimeError(
            f"只有 {len(panel.dates)} 個交易日的資料，至少要 {rules.window * 2} 天；"
            "先執行 `finance-monitor foreign-flows`"
        )
    result = evaluate(panel, rules)
    out = output_dir / utc_now().astimezone(TAIPEI).strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.md").write_text(render(result), encoding="utf-8")
    with (out / "samples.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["date", "code", "group", "horizon", "excess"])
        writer.writerows(result.samples)
    return out
