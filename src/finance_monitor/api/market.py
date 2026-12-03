"""網站用的行情快取，與判斷的事後結果（實際異常報酬、「照抄隔夜」基準）。

事後結果和回測用同一套計算（backtest.SampleBuilder）：反應日、累積異常報酬、開盤後漂移、
基準預測、重疊都相同，只是事件的判斷來自 impacts 表（系統當時寫下的），不是重算。

異常報酬要每檔個股各自做 120 天的滾動迴歸，一次算完整段歷史；所以依「行情與係數有沒有
變」快取，只有新的個股才計算。排程每天更新行情後，第一個請求會重新載入。
"""

import logging
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from finance_monitor.abnormal import load_abnormal_returns
from finance_monitor.backtest import (
    TOTAL,
    MarketData,
    Sample,
    SampleBuilder,
    load_market,
    reaction_day,
)
from finance_monitor.clock import TAIPEI
from finance_monitor.db.models import Article, Asset, Event, FactorExposure, Impact, Price
from finance_monitor.impacts import AssetImpact, EventInput

log = logging.getLogger(__name__)

# 反應日往回多久找可能重疊的事件（連假時新聞到反應日可能隔好幾天）
OVERLAP_LOOKBACK = timedelta(days=10)


class MarketCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: tuple | None = None
        self._data: MarketData | None = None
        self._loaded: set[str] = set()

    @staticmethod
    def _version(session: Session) -> tuple:
        latest, rows = session.execute(
            select(func.max(Price.date), func.count()).select_from(Price)
        ).one()
        versions = session.scalar(select(func.count()).select_from(FactorExposure))
        return (latest, rows, versions)

    def get(self, session: Session, asset_ids: set[str]) -> MarketData | None:
        """asset_ids 的異常報酬已載入的行情；還沒有台股行情時回傳 None。"""
        key = self._version(session)
        with self._lock:
            if key != self._key:
                self._key, self._loaded = key, set()
                try:
                    self._data = load_market(session, set())
                except RuntimeError as exc:  # 還沒有加權指數的行情
                    log.warning("網站沒有行情可用：%s", exc)
                    self._data = None
            if self._data is None:
                return None
            missing = asset_ids - self._loaded
            if missing:
                markets = dict(
                    session.execute(
                        select(Asset.id, Asset.market).where(
                            Asset.id.in_(missing), Asset.asset_type == "tw_stock"
                        )
                    ).all()
                )
                extra = load_abnormal_returns(session, markets, self._data.tw_dates, with_open=True)
                self._data.stocks.returns.update(extra.returns)
                self._data.stocks.abnormal.update(extra.abnormal)
                self._data.stocks.open_abnormal.update(extra.open_abnormal)
                self._loaded |= missing
            return self._data


@dataclass(frozen=True)
class EventJudgments:
    event_id: int
    event: EventInput
    impacts: list[AssetImpact]


def outcomes(
    session: Session, cache: MarketCache, items: list[EventJudgments]
) -> dict[tuple[int, str], Sample]:
    """(event_id, asset_id) → 事後結果（total 那一筆樣本）。items 要依事件時間先後排列。
    行情還沒到反應日、或還沒有行情時，不在結果裡。"""
    assets = {i.asset_id for item in items for i in item.impacts}
    if not assets:
        return {}
    market = cache.get(session, assets)
    if market is None:
        return {}
    by_event = {item.event_id: item.impacts for item in items}
    builder = SampleBuilder(session, market, lambda event_id, _: by_event[event_id], None)
    results = {
        (s.event_id, s.asset_id): s
        for s in builder.samples([(item.event_id, item.event) for item in items])
        if s.group == TOTAL
    }
    _mark_overlaps(session, market, results)
    return results


def _mark_overlaps(
    session: Session, market: MarketData, results: dict[tuple[int, str], Sample]
) -> None:
    """重疊要看所有即時事件，不只這次查詢的幾個：同一檔個股、同一個反應日有別的事件。"""
    if not results:
        return
    days = [s.day for s in results.values()]
    low = datetime.combine(min(days) - OVERLAP_LOOKBACK, time(), TAIPEI)
    high = datetime.combine(max(days) + timedelta(days=1), time(), TAIPEI)
    rows = session.execute(
        select(Impact.event_id, Impact.asset_id, Article.first_seen_at)
        .join(Event, Event.id == Impact.event_id)
        .join(Article, Article.id == Event.first_article_id)
        .where(
            Impact.asset_id.in_({a for _, a in results}),
            Article.ingest_mode == "live",
            Article.first_seen_at >= low,
            Article.first_seen_at < high,
        )
        .distinct()
    )
    events_on: dict[tuple[str, date], set[int]] = defaultdict(set)
    for event_id, asset_id, seen in rows:
        aligned = reaction_day(seen, market.tw_dates, market.us_closes)
        if aligned is not None:
            events_on[(asset_id, market.tw_dates[aligned[0]])].add(event_id)
    for (event_id, asset_id), s in results.items():
        s.overlap = len(events_on[(asset_id, s.day)] | {event_id}) > 1
