"""已反映程度（spec「驗證方法」）：判斷的方向，隔夜市場是不是已經反應了。

用反應日開盤前的隔夜快照（ingest/overnight.py）與「照抄隔夜」基準係數（baseline，對異常報酬），
算出每檔個股的「隔夜隱含異常報酬」= β × 隔夜指標的對數變動（只用 |t| 最大的那一個指標，
和 baseline.predict 相同），再和這檔個股異常報酬的標準差 σ 比較：

- mostly（多半已反映）：方向和判斷相同，且幅度 ≥ 1 σ。
- partial（部分反映）：方向相同，幅度在 NEAR_ZERO σ 到 1 σ 之間。
- not_yet（尚未反映）：方向相反，或幅度 < NEAR_ZERO σ（幾乎沒動）。

用哪一批快照：事件之後、反應日開盤（09:00）之前的最後一批。反應日還不知道（行情還沒到那天，
例如開盤前看今天的事件）時，用事件之後的最後一批。盤中的事件在反應日開盤之後才出現，沒有快照，
所以沒有已反映程度。

這個值只在畫面上即時計算，不寫進 impacts：隔夜報價常在判斷寫入之後才出來（spec「資料庫結構」）。
"""

import math
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from finance_monitor.backtest import TW_OPEN, BaselineBook, MarketData, reaction_day
from finance_monitor.baseline import MODEL, predict_from
from finance_monitor.clock import TAIPEI, to_utc
from finance_monitor.db.models import OvernightSnapshot

LEVELS = ("mostly", "partial", "not_yet")
NEAR_ZERO = 0.1  # σ 的倍數；小於這個幅度算「幾乎沒動」
SIGMA_WINDOW = 250  # 反應日之前多少個交易日的異常報酬算 σ
SIGMA_MIN_OBS = 60


@dataclass(frozen=True)
class Reflection:
    level: str  # mostly／partial／not_yet
    implied: float  # 隔夜隱含異常報酬
    sigma: float  # 這檔個股日異常報酬的標準差
    regressor_id: str  # 用了哪一個隔夜指標
    taken_at: datetime  # 快照時間


def classify(direction: int, implied: float, sigma: float) -> str:
    if direction * implied <= 0 or abs(implied) < NEAR_ZERO * sigma:
        return "not_yet"
    return "mostly" if abs(implied) >= sigma else "partial"


def sigma_before(values: list[float | None], end: int) -> float | None:
    """values[:end] 最後 SIGMA_WINDOW 天的標準差（樣本標準差）。"""
    window = [v for v in values[max(0, end - SIGMA_WINDOW) : end] if v is not None]
    if len(window) < SIGMA_MIN_OBS:
        return None
    mean = sum(window) / len(window)
    return math.sqrt(sum((v - mean) ** 2 for v in window) / (len(window) - 1))


class OvernightBook:
    """快照的批次與各批次的隔夜變動（對數），一次查詢期間只載入一次。"""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.batches = list(
            session.scalars(
                select(OvernightSnapshot.taken_at).distinct().order_by(OvernightSnapshot.taken_at)
            )
        )
        self._changes: dict[datetime, dict[str, float]] = {}

    def batch_for(self, as_of: datetime, before: datetime | None) -> datetime | None:
        """as_of 之後、before（反應日開盤）之前的最後一批；before 為 None 時不設上限。"""
        as_of = to_utc(as_of)
        candidates = [t for t in self.batches if t > as_of and (before is None or t < before)]
        return candidates[-1] if candidates else None

    def changes(self, taken_at: datetime) -> dict[str, float]:
        if taken_at not in self._changes:
            self._changes[taken_at] = {
                s.asset_id: math.log(s.last_price / s.ref_close)
                for s in self.session.scalars(
                    select(OvernightSnapshot).where(OvernightSnapshot.taken_at == taken_at)
                )
                if s.ref_close and s.ref_close > 0 and s.last_price > 0
            }
        return self._changes[taken_at]


def reflections(
    session: Session,
    market: MarketData | None,
    items: list[tuple[int, datetime, list[tuple[str, int]]]],
) -> dict[tuple[int, str], Reflection]:
    """items 是 (event_id, 事件時間, [(asset_id, 判斷方向)])。
    回傳 (event_id, asset_id) → 已反映程度；沒有快照、沒有基準係數或湊不出 σ 的不在結果裡。"""
    if market is None or not items:
        return {}
    overnight = OvernightBook(session)
    if not overnight.batches:
        return {}
    coefs = BaselineBook(session)
    result = {}
    for event_id, as_of, judgments in items:
        aligned = reaction_day(as_of, market.tw_dates, market.us_closes)
        if aligned is None:
            end, before = len(market.tw_dates), None
        else:
            end = aligned[0]
            before = datetime.combine(market.tw_dates[end], TW_OPEN, TAIPEI)
        taken_at = overnight.batch_for(as_of, before)
        if taken_at is None:
            continue
        changes = overnight.changes(taken_at)
        for asset_id, direction in judgments:
            ar = market.stocks.abnormal.get(asset_id)
            sigma = sigma_before(ar, end) if ar else None
            if not sigma:
                continue
            prediction = predict_from(coefs.coefs(MODEL, asset_id, taken_at), changes)
            if prediction is None:
                continue
            result[(event_id, asset_id)] = Reflection(
                level=classify(direction, prediction.implied, sigma),
                implied=prediction.implied,
                sigma=sigma,
                regressor_id=prediction.regressor_id,
                taken_at=taken_at,
            )
    return result
