"""「照抄隔夜」基準係數（spec「驗證方法」），寫入 factor_exposures。

每檔台股對每個隔夜指標各做單變量迴歸，被解釋變數有兩種，各存成一個 model：
- baseline：台股第 t 天的異常報酬（abnormal.py），和系統預測的對象相同。信心度「高」的
  門檻、已反映程度都用這一組。
- baseline_raw：台股第 t 天的原始報酬（還原價）。隔夜行情反映的大多是整個大盤，異常報酬
  扣掉了這部分，所以另外估這一組，只在回測報告對照（spec v0.12 已決定事項）。

其餘規則兩組相同：
- 隔夜指標：費城半導體、那斯達克 100，加上個股本身的 ADR（seeds/market_assets.csv 的
  tw_asset_id 欄）。變動用對數報酬，時間對齊和美國時段的因子相同（前一個美國交易日）。
- 窗口、最少樣本數、版本（每月最後一個台股交易日，月底過 SETTLE_DAYS 天才估）都和因子
  敏感度相同；但異常報酬的 β 要再往前 BETA_WINDOW 天，所以要 WINDOW + BETA_WINDOW 天的
  歷史才估第一版（2023-01 起的行情，第一版約在 2024 年中）。
- 和因子不同：不論 t 值大小都存。每檔個股都要有基準預測，才能和系統在同一批樣本上比較。

基準預測（predict）只用該版本 |t| 最大的那一個指標，不把幾個指標加總：費半、那斯達克與
ADR 彼此高度相關，加總會重複計算同一個衝擊；用 2023–2026 的資料試過，多變量迴歸的樣本外
命中率也沒有比較好。
"""

import logging
import math
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import Engine, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.abnormal import BETA_WINDOW, abnormal_returns, market_index_id
from finance_monitor.clock import taipei_today
from finance_monitor.db.models import Asset, FactorExposure
from finance_monitor.exposures import (
    CALENDAR_ASSET,
    MIN_OBS,
    WINDOW,
    exposures_as_of,
    factor_changes,
    load_series,
    month_ends,
    regress,
    stock_returns,
)
from finance_monitor.universe import adr_underlyings

log = logging.getLogger(__name__)

MODEL = "baseline"  # 異常報酬
RAW_MODEL = "baseline_raw"  # 原始報酬
MODELS = (MODEL, RAW_MODEL)
COMMON_REGRESSORS = ("idx:SOX", "idx:NDX")


@dataclass
class BaselineSummary:
    versions: list[date] = field(default_factory=list)  # 任一組有新增的月份
    rows: dict[str, int] = field(default_factory=lambda: dict.fromkeys(MODELS, 0))
    skipped: dict[str, str] = field(default_factory=dict)  # 指標 → 原因


def estimate_version(
    window_end: date,
    tw_dates: list[date],
    targets: dict[str, list[float | None]],
    changes: dict[str, list[float | None]],
    adr_of: dict[str, str],
    model: str = MODEL,
) -> list[dict]:
    """一個 window_end、一個 model 的所有基準係數，回傳要寫入 factor_exposures 的列。
    targets 是各個股對齊到台股交易日的被解釋變數（異常報酬或原始報酬）。"""
    end = bisect_right(tw_dates, window_end)
    start = max(0, end - WINDOW)
    rows = []
    for asset_id, ys in targets.items():
        regressors = [*COMMON_REGRESSORS]
        if asset_id in adr_of:
            regressors.append(adr_of[asset_id])
        for regressor_id in regressors:
            if regressor_id not in changes:
                continue
            pairs = [
                (x, y)
                for x, y in zip(changes[regressor_id][start:end], ys[start:end], strict=True)
                if x is not None and y is not None
            ]
            if len(pairs) < MIN_OBS:
                continue
            est = regress([p[0] for p in pairs], [p[1] for p in pairs])
            if est is None:
                continue
            rows.append(
                {
                    "asset_id": asset_id,
                    "regressor_id": regressor_id,
                    "model": model,
                    "rho": est.rho,
                    "beta": est.beta,
                    "t_stat": est.t_stat if math.isfinite(est.t_stat) else 999.0,
                    "n": est.n,
                    "lag_days": 1,
                    "window_end": window_end,
                }
            )
    return rows


def update_baseline(
    engine: Engine,
    *,
    today: date | None = None,
    adr_of: dict[str, str] | None = None,
    progress: Callable[[date, int], None] | None = None,
) -> BaselineSummary:
    """兩組都估計所有還沒估過的月份。adr_of 是台股 → ADR，預設讀 market_assets.csv。
    兩組用同一批月份（都從湊得出異常報酬的時候開始），才能在同一批樣本上比較。"""
    today = today or taipei_today()
    adr_of = adr_underlyings() if adr_of is None else adr_of
    summary = BaselineSummary()
    with Session(engine) as session:
        stocks = {
            asset_id: market
            for asset_id, market in session.execute(
                select(Asset.id, Asset.market).where(Asset.asset_type == "tw_stock")
            )
        }
        indexes = sorted({market_index_id(m) for m in stocks.values()} | {CALENDAR_ASSET})
        regressor_ids = [*COMMON_REGRESSORS, *sorted(set(adr_of.values()))]
        series = load_series(session, [*indexes, *regressor_ids, *stocks])
        done = {
            (model, window_end)
            for model, window_end in session.execute(
                select(FactorExposure.model, FactorExposure.window_end)
                .where(FactorExposure.model.in_(MODELS))
                .distinct()
            )
        }
    tw_dates = [d for d, _ in series.get(CALENDAR_ASSET, [])]
    if len(tw_dates) <= WINDOW + BETA_WINDOW:
        raise RuntimeError(f"{CALENDAR_ASSET} 只有 {len(tw_dates)} 天行情，先回補台股行情")

    missing_adr = sorted(a for a in adr_of if a not in stocks)
    if missing_adr:
        log.warning("ADR 對應的台股不在股票池：%s", ", ".join(missing_adr))
    changes = {}
    for regressor_id in regressor_ids:
        if series.get(regressor_id):
            changes[regressor_id] = factor_changes(
                series[regressor_id], tw_dates, lagged=True, diff=False
            )
        else:
            summary.skipped[regressor_id] = "沒有行情"
    market_returns = {i: stock_returns(series.get(i, []), tw_dates) for i in indexes}
    raw = {a: stock_returns(series[a], tw_dates) for a in stocks if series.get(a)}
    targets = {
        MODEL: {
            a: abnormal_returns(r, market_returns[market_index_id(stocks[a])])
            for a, r in raw.items()
        },
        RAW_MODEL: raw,
    }

    # 異常報酬的 β 要再往前 BETA_WINDOW 天，所以第一版比因子晚
    for window_end in month_ends(tw_dates, today=today, history=WINDOW + BETA_WINDOW):
        todo = [m for m in MODELS if (m, window_end) not in done]
        if not todo:
            continue
        rows = [
            row
            for m in todo
            for row in estimate_version(window_end, tw_dates, targets[m], changes, adr_of, m)
        ]
        if rows:
            with Session(engine) as session, session.begin():
                session.execute(insert(FactorExposure).on_conflict_do_nothing(), rows)
        summary.versions.append(window_end)
        for row in rows:
            summary.rows[row["model"]] += 1
        log.info("照抄隔夜基準 %s：%d 筆（%s）", window_end, len(rows), "、".join(todo))
        if progress:
            progress(window_end, len(rows))
    return summary


@dataclass(frozen=True)
class BaselinePrediction:
    regressor_id: str
    beta: float
    t_stat: float
    window_end: date
    implied: float  # beta × 指標變動：baseline 是隔夜隱含異常報酬，baseline_raw 是隱含報酬

    @property
    def direction(self) -> int:
        return (self.implied > 0) - (self.implied < 0)


def pick_regressor(coefs: list[FactorExposure]) -> FactorExposure | None:
    """基準預測用的指標：|t| 最大的那一個。"""
    return max(coefs, key=lambda e: abs(e.t_stat), default=None)


def predict(
    session: Session,
    asset_id: str,
    as_of: datetime,
    changes: dict[str, float],
    model: str = MODEL,
) -> BaselinePrediction | None:
    """as_of 當時的「照抄隔夜」基準預測。changes 是各隔夜指標前一個美國交易日的對數報酬
    （回測用收盤價，上線用 overnight_snapshots）。沒有變動資料的指標不列入選擇；
    那一版沒有這檔個股的係數時回傳 None。"""
    coefs = [
        e for e in exposures_as_of(session, asset_id, model, as_of) if e.regressor_id in changes
    ]
    chosen = pick_regressor(coefs)
    if chosen is None:
        return None
    return BaselinePrediction(
        regressor_id=chosen.regressor_id,
        beta=chosen.beta,
        t_stat=chosen.t_stat,
        window_end=chosen.window_end,
        implied=chosen.beta * changes[chosen.regressor_id],
    )


def daily_update(engine: Engine | None = None) -> BaselineSummary:
    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    return update_baseline(engine)
