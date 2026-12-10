"""外資籌碼的擷取與寫入（spec「外資籌碼觀察」v0.26）。

- 每個市場、每一天依序抓日行情、三大法人買賣超、外資持股，各自記在 chip_fetches；中斷後重跑會
  跳過已經抓過的（--force 才重抓）。
- 日行情是空的、而且是今天以前的日子，視為休市：三個來源都記 rows = 0，之後不再查。
- 今天的資料可能還沒公布（櫃買中心的外資持股 18:00 才更新），空的不記錄，下一次再抓。
- 行情有資料、但買賣超或持股是空的過去日子，也不記錄（下一次再試），並寫警告。
- 證交所限速每 3 秒一個請求（tw_sources），回補時不要同時跑兩個程序。
"""

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol

from sqlalchemy import Engine, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.clock import taipei_today
from finance_monitor.db.models import (
    ChipFetch,
    ForeignHolding,
    InstitutionalFlow,
    MarketQuote,
    TwStock,
)
from finance_monitor.db.session import write_session
from finance_monitor.ingest.chip_sources import (
    KINDS,
    Flow,
    Holding,
    Quote,
    TpexChipSource,
    TwseChipSource,
)

log = logging.getLogger(__name__)

# 第一次回補 6 個月（2026-12-09 決定；之後可能延長到 2 年，用 --start 指定即可）
DEFAULT_HISTORY_DAYS = 183
# 排程每天往回重抓的天數，補上前幾次還沒公布的資料
DAILY_LOOKBACK_DAYS = 10
_CHUNK = 500

_TABLES = {"quotes": MarketQuote, "flows": InstitutionalFlow, "holdings": ForeignHolding}


class ChipSource(Protocol):
    market: str

    def quotes(self, day: date) -> list[Quote]: ...
    def flows(self, day: date) -> list[Flow]: ...
    def holdings(self, day: date) -> list[Holding]: ...


def source_key(market: str, kind: str) -> str:
    return f"{market.lower()}_{kind}"


@dataclass
class ChipSummary:
    days: int = 0  # 有交易的日子（任一市場有行情）
    holidays: int = 0
    rows: dict[str, int] = field(default_factory=dict)  # source → 寫入筆數
    pending: list[tuple[str, date]] = field(default_factory=list)  # 還沒有資料的 (source, 日期)


def _weekdays(start: date, end: date) -> list[date]:
    days, d = [], start
    while d <= end:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _done(engine: Engine, start: date, end: date) -> set[tuple[str, date]]:
    with Session(engine) as session:
        return set(
            session.execute(
                select(ChipFetch.source, ChipFetch.date).where(ChipFetch.date.between(start, end))
            ).all()
        )


def _row(day: date, item: Quote | Flow | Holding) -> dict[str, Any]:
    row = asdict(item)
    row.pop("name")
    return {"date": day, **row}


def _upsert(session: Session, model: type, rows: list[dict[str, Any]], keys: Sequence[str]) -> None:
    for i in range(0, len(rows), _CHUNK):
        chunk = rows[i : i + _CHUNK]
        stmt = insert(model).values(chunk)
        update = {c: stmt.excluded[c] for c in chunk[0] if c not in keys}
        session.execute(stmt.on_conflict_do_update(index_elements=list(keys), set_=update))


def _mark(session: Session, keys: Iterable[str], day: date, rows: int) -> None:
    _upsert(
        session,
        ChipFetch,
        [{"source": k, "date": day, "rows": rows} for k in keys],
        ("source", "date"),
    )


def store(
    engine: Engine, market: str, kind: str, day: date, items: list[Quote | Flow | Holding]
) -> int:
    """寫入一個來源一天的資料（同一天重抓時覆蓋），並記錄已抓過。"""
    with write_session(engine) as session, session.begin():
        stocks = {i.code: {"code": i.code, "name": i.name, "market": market} for i in items}
        if kind == "quotes":
            _upsert(session, TwStock, list(stocks.values()), ("code",))
        else:
            # 買賣超與持股可能有當天沒有成交的個股：只補還不認得的代號，不改名稱與市場別
            known = set(session.scalars(select(TwStock.code).where(TwStock.code.in_(stocks))))
            new = [s for c, s in stocks.items() if c not in known]
            if new:
                session.execute(insert(TwStock).values(new).on_conflict_do_nothing())
        _upsert(session, _TABLES[kind], [_row(day, i) for i in items], ("date", "code"))
        _mark(session, [source_key(market, kind)], day, len(items))
    return len(items)


def update_chips(
    engine: Engine,
    start: date,
    end: date | None = None,
    *,
    sources: Sequence[ChipSource] | None = None,
    force: bool = False,
    progress: Callable[[date, dict[str, int]], None] | None = None,
    today: date | None = None,
) -> ChipSummary:
    today = today or taipei_today()
    end = min(end or today, today)
    sources = sources or [TwseChipSource(), TpexChipSource()]
    done = set() if force else _done(engine, start, end)
    summary = ChipSummary()
    for day in _weekdays(start, end):
        written: dict[str, int] = {}
        traded = marked = False
        for src in sources:
            keys = {kind: source_key(src.market, kind) for kind in KINDS}
            todo = [k for k in KINDS if (keys[k], day) not in done]
            if not todo:
                traded = True
                continue
            if "quotes" in todo:
                quotes = src.quotes(day)
                if not quotes:
                    if day < today:
                        with write_session(engine) as session, session.begin():
                            _mark(session, keys.values(), day, 0)
                        marked = True
                    else:
                        summary.pending += [(keys[k], day) for k in todo]
                    continue
                written[keys["quotes"]] = store(engine, src.market, "quotes", day, quotes)
            traded = True
            for kind in ("flows", "holdings"):
                if kind not in todo:
                    continue
                items = getattr(src, kind)(day)
                if not items:
                    summary.pending.append((keys[kind], day))
                    if day < today:
                        log.warning("%s %s 有行情卻沒有資料，下次再抓", keys[kind], day)
                    continue
                written[keys[kind]] = store(engine, src.market, kind, day, items)
        if traded:
            summary.days += 1
        elif marked:
            summary.holidays += 1
        for k, n in written.items():
            summary.rows[k] = summary.rows.get(k, 0) + n
        if progress and written:
            progress(day, written)
    return summary


def default_start(engine: Engine, *, lookback_days: int = DAILY_LOOKBACK_DAYS) -> date:
    """還沒抓過時從 6 個月前開始；抓過的話從最後一天往回 lookback_days 天。"""
    with Session(engine) as session:
        last = session.scalar(select(func.max(ChipFetch.date)).where(ChipFetch.rows > 0))
    if last is None:
        return taipei_today() - timedelta(days=DEFAULT_HISTORY_DAYS)
    return last - timedelta(days=lookback_days)


def daily_update(engine: Engine | None = None) -> ChipSummary:
    """排程用：只往回補最近幾天；第一次的 6 個月回補用 `finance-monitor foreign-flows`。"""
    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    start = taipei_today() - timedelta(days=DAILY_LOOKBACK_DAYS)
    summary = update_chips(engine, start)
    log.info("外資籌碼：%d 個交易日，寫入 %s", summary.days, summary.rows)
    return summary
