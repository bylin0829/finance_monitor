"""台股行情的寫入、斷點續抓與 adj_close。交易所用假的來源代替，不連網。"""

from datetime import date, timedelta

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import Price, PriceAdjustment
from finance_monitor.ingest.tw_prices import adjusted_closes, update_tw_prices
from finance_monitor.ingest.tw_sources import Adjustment, DailyBar
from finance_monitor.universe import sync_assets


def test_adjusted_closes_multiplies_later_ratios():
    closes = [(date(2025, 1, d), c) for d, c in [(1, 100.0), (2, 100.0), (3, 90.0), (6, 45.0)]]
    ratios = [(date(2025, 1, 3), 0.9), (date(2025, 1, 6), 0.5)]
    assert adjusted_closes(closes, ratios) == pytest.approx([45.0, 45.0, 45.0, 45.0])


def test_adjusted_closes_without_adjustments_equals_close():
    closes = [(date(2025, 1, 1), 10.0), (date(2025, 1, 2), 11.0)]
    assert adjusted_closes(closes, []) == [10.0, 11.0]


# ---------- 假的交易所 ----------

# 2025 年 1–2 月的交易日（略過週末與 1/27–1/31 春節）
CALENDAR = [
    d
    for d in (date(2025, 1, 1) + timedelta(days=i) for i in range(59))
    if d.weekday() < 5 and not date(2025, 1, 27) <= d <= date(2025, 1, 31) and d != date(2025, 1, 1)
]


class FakeTwse:
    INDEX_CODE = "TAIEX"

    def __init__(self, published_through: date, adjustments: list[Adjustment] | None = None):
        self.published_through = published_through
        self.adjs = adjustments or []
        self.daily_calls: list[date] = []
        self.index_calls: list[date] = []

    def _days(self, month: date) -> list[date]:
        return [d for d in CALENDAR if d.replace(day=1) == month and d <= self.published_through]

    def daily_quotes(self, day: date) -> list[DailyBar]:
        self.daily_calls.append(day)
        if day not in CALENDAR or day > self.published_through:
            return []
        return [
            DailyBar("2330", day, 99.0, 101.0, 98.0, 100.0, 1000.0),
            DailyBar("1101", day, 30.0, 31.0, 29.0, 30.0, 500.0),
            DailyBar("8888", day, 1.0, 1.0, 1.0, 1.0, 1.0),  # 不在股票池
        ]

    def index_month(self, month: date) -> list[DailyBar]:
        self.index_calls.append(month)
        return [DailyBar("TAIEX", d, 1.0, 1.0, 1.0, 20000.0, None) for d in self._days(month)]

    def adjustments(self, start: date, end: date) -> list[Adjustment]:
        return [a for a in self.adjs if start <= a.ex_date <= end]


class FakeTpex(FakeTwse):
    INDEX_CODE = "TPEX"

    def __init__(self, published_through: date):
        super().__init__(published_through)
        self.stock_calls: list[tuple[str, date]] = []

    def stock_month(self, code: str, month: date) -> list[DailyBar]:
        self.stock_calls.append((code, month))
        return [DailyBar(code, d, 1.0, 1.0, 1.0, 80.0, 1000.0) for d in self._days(month)]

    def index_month(self, month: date) -> list[DailyBar]:
        self.index_calls.append(month)
        return [DailyBar("TPEX", d, 1.0, 1.0, 1.0, 250.0, None) for d in self._days(month)]


def _asset(id_: str, asset_type: str, code: str, market: str) -> dict[str, str]:
    return {
        "id": id_,
        "asset_type": asset_type,
        "code": code,
        "name": code,
        "market": market,
        "timezone": "Asia/Taipei",
    }


UNIVERSE = [
    _asset("idx:TAIEX", "index", "TAIEX", "TWSE"),
    _asset("idx:TPEX", "index", "TPEX", "TPEx"),
    _asset("tw:2330", "tw_stock", "2330", "TWSE"),
    _asset("tw:1101", "tw_stock", "1101", "TWSE"),
    _asset("tw:5347", "tw_stock", "5347", "TPEx"),
]


@pytest.fixture
def engine(fresh_engine: Engine) -> Engine:
    with Session(fresh_engine) as session, session.begin():
        sync_assets(session, UNIVERSE)
    return fresh_engine


def _prices(engine: Engine, asset_id: str) -> list[Price]:
    with Session(engine) as session:
        return list(
            session.scalars(select(Price).where(Price.asset_id == asset_id).order_by(Price.date))
        )


db = pytest.mark.db


@db
def test_backfill_writes_universe_prices_and_indices(engine: Engine):
    twse, tpex = FakeTwse(date(2025, 2, 28)), FakeTpex(date(2025, 2, 28))
    summary = update_tw_prices(
        date(2025, 1, 1), date(2025, 2, 28), engine=engine, twse=twse, tpex=tpex,
        today=date(2025, 3, 3),
    )  # fmt: skip

    assert [p.date for p in _prices(engine, "tw:2330")] == CALENDAR
    assert [p.date for p in _prices(engine, "tw:5347")] == CALENDAR
    assert len(_prices(engine, "idx:TAIEX")) == len(_prices(engine, "idx:TPEX")) == len(CALENDAR)
    # 上市個股只在交易日請求（交易日曆來自指數），不在股票池的代號不寫入
    assert sorted(twse.daily_calls) == CALENDAR
    with Session(engine) as session:
        assert session.scalar(select(Price).where(Price.asset_id == "tw:8888")) is None
    assert summary.price_rows == 5 * len(CALENDAR)
    assert all(p.adj_close == p.close for p in _prices(engine, "tw:2330"))


@db
def test_rerun_skips_stored_days_and_months(engine: Engine):
    kwargs = {"engine": engine, "today": date(2025, 3, 3)}
    update_tw_prices(
        date(2025, 1, 1), date(2025, 2, 28),
        twse=FakeTwse(date(2025, 2, 28)), tpex=FakeTpex(date(2025, 2, 28)), **kwargs,
    )  # fmt: skip

    twse, tpex = FakeTwse(date(2025, 2, 28)), FakeTpex(date(2025, 2, 28))
    summary = update_tw_prices(date(2025, 1, 1), date(2025, 2, 28), twse=twse, tpex=tpex, **kwargs)

    assert twse.daily_calls == []
    # 1 月之後已有 2 月的資料，視為完整、不重抓；2 月之後還沒有資料，要重抓確認
    assert twse.index_calls == [date(2025, 2, 1)]
    assert tpex.stock_calls == [("5347", date(2025, 2, 1))]
    # 重抓的是 2 月的兩個指數與上櫃個股
    assert summary.price_rows == 3 * len([d for d in CALENDAR if d.month == 2])

    twse = FakeTwse(date(2025, 2, 28))
    update_tw_prices(
        date(2025, 1, 1), date(2025, 1, 31), twse=twse, tpex=tpex, force=True, **kwargs
    )
    assert sorted(twse.daily_calls) == [d for d in CALENDAR if d.month == 1]


@db
def test_month_fetched_midway_is_completed_later(engine: Engine):
    """月中抓過一次，下個月更新時要補齊上個月後半段，而不是因為「這個月有資料」就跳過。"""
    mid = date(2025, 2, 14)
    update_tw_prices(
        date(2025, 2, 1), mid, engine=engine, twse=FakeTwse(mid), tpex=FakeTpex(mid), today=mid
    )
    assert _prices(engine, "tw:5347")[-1].date == mid

    later = date(2025, 3, 4)
    update_tw_prices(
        date(2025, 2, 4), later, engine=engine,
        twse=FakeTwse(later), tpex=FakeTpex(later), today=later,
    )  # fmt: skip
    february = [d for d in CALENDAR if d.month == 2]
    for asset_id in ("tw:2330", "tw:5347", "idx:TAIEX", "idx:TPEX"):
        assert [p.date for p in _prices(engine, asset_id) if p.date.month == 2] == february


@db
def test_current_month_tries_weekdays_not_yet_in_index_history(engine: Engine):
    """當天的指數歷史還沒更新時，仍然要試著抓當天的個股行情。"""
    today = date(2025, 2, 14)

    class LaggingIndex(FakeTwse):
        def index_month(self, month: date) -> list[DailyBar]:
            return [b for b in super().index_month(month) if b.date < today]

    twse = LaggingIndex(today)
    update_tw_prices(today, today, engine=engine, twse=twse, tpex=FakeTpex(today), today=today)
    assert twse.daily_calls == [today]
    assert _prices(engine, "tw:2330")[-1].date == today


@db
def test_adjustments_drive_adj_close_and_jump_warning(engine: Engine):
    ex_date = date(2025, 2, 3)
    adjs = [
        Adjustment("2330", ex_date, "ex_rights", 100.0, 95.0, "test"),
        Adjustment("8888", ex_date, "ex_rights", 10.0, 9.0, "test"),  # 不在股票池
    ]

    class Drop(FakeTwse):
        def daily_quotes(self, day: date) -> list[DailyBar]:
            bars = super().daily_quotes(day)
            # 1101 在 2/3 跌到 15 元，卻沒有對應的價格調整
            return [
                DailyBar(b.code, b.date, b.open, b.high, b.low, 15.0, b.volume)
                if b.code == "1101" and b.date >= ex_date
                else b
                for b in bars
            ]

    end = date(2025, 2, 28)
    summary = update_tw_prices(
        date(2025, 1, 1), end, engine=engine,
        twse=Drop(end, adjs), tpex=FakeTpex(end), today=date(2025, 3, 3),
    )  # fmt: skip

    assert summary.adjustments == 1
    for p in _prices(engine, "tw:2330"):
        assert p.adj_close == pytest.approx(95.0 if p.date < ex_date else 100.0)
    assert summary.jumps == ["tw:1101 2025-02-03 -50.0%"]

    # 之後補進更晚的除權息，之前的 adj_close 要跟著重算
    with Session(engine) as session, session.begin():
        session.add(
            PriceAdjustment(
                asset_id="tw:2330",
                ex_date=date(2025, 2, 10),
                kind="ex_rights",
                prev_close=100.0,
                ref_price=50.0,
                source="test",
            )
        )
    update_tw_prices(
        date(2025, 2, 20), end, engine=engine,
        twse=FakeTwse(end), tpex=FakeTpex(end), today=date(2025, 3, 3),
    )  # fmt: skip
    first = _prices(engine, "tw:2330")[0]
    assert first.adj_close == pytest.approx(100.0 * 0.95 * 0.5)


@db
def test_requires_universe(fresh_engine: Engine):
    with pytest.raises(RuntimeError, match="universe-sync"):
        update_tw_prices(
            date(2025, 1, 1), date(2025, 1, 31), engine=fresh_engine,
            twse=FakeTwse(date(2025, 1, 31)), tpex=FakeTpex(date(2025, 1, 31)),
            today=date(2025, 2, 3),
        )  # fmt: skip
