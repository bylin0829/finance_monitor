"""外資籌碼頁的查詢（spec「外資籌碼觀察」v0.26）：買賣超排行、布局候選、個股的外資走勢。

排行與布局訊號要用最近幾十個交易日的全市場資料，依 chip_fetches 有沒有變快取；
排程每天抓完資料後，第一個請求會重新載入。
"""

import threading
from dataclasses import asdict

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from finance_monitor.api import schemas
from finance_monitor.db.models import (
    ChipFetch,
    ForeignHolding,
    InstitutionalFlow,
    MarketQuote,
    TwStock,
)
from finance_monitor.foreign_flows import (
    RULES,
    Features,
    Panel,
    Signal,
    asset_ids,
    candidates,
    compute_features,
    ranking,
    recent_panel,
    signal_day,
    signal_of,
)

# 布局訊號要 window 天的買賣超，加上持股比率和 window 天前比較，再留一點餘裕
PANEL_DAYS = RULES.window * 2 + 25
SERIES_DAYS = 120


class FlowCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: tuple | None = None
        self._value: tuple[Panel, Features] | None = None

    def get(self, session: Session) -> tuple[Panel, Features]:
        key = tuple(session.execute(select(func.count(), func.max(ChipFetch.fetched_at))).one())
        with self._lock:
            if key != self._key or self._value is None:
                panel = recent_panel(session, PANEL_DAYS)
                self._value = (panel, compute_features(panel))
                self._key = key
            return self._value


def _signal_out(s: Signal, ids: dict[str, str]) -> schemas.SignalOut:
    return schemas.SignalOut(
        code=s.code,
        name=s.name,
        market=s.market,
        asset_id=ids.get(s.code),
        candidate=s.candidate,
        met=s.met,
        eligible=s.eligible,
        net_sum=s.net_sum,
        net_pct=s.net_pct,
        conditions=[schemas.ConditionOut(**asdict(c)) for c in s.conditions],
    )


def rank(
    session: Session, cache: FlowCache, *, days: int, side: str, market: str | None, limit: int
) -> schemas.ForeignRank:
    panel, features = cache.get(session)
    day = signal_day(features)
    rows = ranking(panel, day, days, side=side, market=market, limit=limit) if day else []
    ids = asset_ids(session)
    return schemas.ForeignRank(
        day=day,
        days=days,
        side=side,
        market=market,
        rows=[schemas.ForeignRankRow(**asdict(r), asset_id=ids.get(r.code)) for r in rows],
    )


def accumulation(
    session: Session, cache: FlowCache, *, market: str | None
) -> schemas.ForeignAccumulation:
    panel, features = cache.get(session)
    day = signal_day(features)
    ids = asset_ids(session)
    signals = candidates(features, panel, day, market) if day else []
    return schemas.ForeignAccumulation(
        day=day,
        rules={k: float(v) for k, v in asdict(features.rules).items()},
        candidates=[_signal_out(s, ids) for s in signals],
    )


def stock(session: Session, cache: FlowCache, code: str) -> schemas.ForeignStock | None:
    info = session.get(TwStock, code)
    if info is None:
        return None
    panel, features = cache.get(session)
    day = signal_day(features)
    dates = list(
        session.scalars(
            select(MarketQuote.date)
            .where(MarketQuote.code == code)
            .order_by(MarketQuote.date.desc())
            .limit(SERIES_DAYS)
        )
    )
    series: list[schemas.FlowPoint] = []
    if dates:
        start = min(dates)
        closes = dict(
            session.execute(
                select(MarketQuote.date, MarketQuote.close).where(
                    MarketQuote.code == code, MarketQuote.date >= start
                )
            ).all()
        )
        flows = {
            d: (f, t)
            for d, f, t in session.execute(
                select(
                    InstitutionalFlow.date,
                    InstitutionalFlow.foreign_net,
                    InstitutionalFlow.trust_net,
                ).where(InstitutionalFlow.code == code, InstitutionalFlow.date >= start)
            )
        }
        fetched = set(
            session.scalars(
                select(ChipFetch.date).where(
                    ChipFetch.source == f"{info.market.lower()}_flows",
                    ChipFetch.rows > 0,
                    ChipFetch.date >= start,
                )
            )
        )
        ratios = dict(
            session.execute(
                select(ForeignHolding.date, ForeignHolding.foreign_ratio).where(
                    ForeignHolding.code == code, ForeignHolding.date >= start
                )
            ).all()
        )
        for d in sorted(dates):
            # 當天抓過買賣超卻沒有這檔個股：三大法人都沒有交易，記 0
            foreign, trust = flows.get(d, (0, 0) if d in fetched else (None, None))
            series.append(
                schemas.FlowPoint(
                    date=d,
                    close=closes.get(d),
                    foreign_net=foreign,
                    trust_net=trust,
                    foreign_ratio=ratios.get(d),
                )
            )
    ids = asset_ids(session)
    signal = signal_of(features, panel, day, code) if day else None
    return schemas.ForeignStock(
        code=info.code,
        name=info.name,
        market=info.market,
        asset_id=ids.get(code),
        day=day,
        series=series,
        signal=_signal_out(signal, ids) if signal else None,
    )
