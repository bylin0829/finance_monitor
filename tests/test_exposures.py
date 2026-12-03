"""因子敏感度：迴歸、時間對齊（美國時段落後一天、假日累積）、版本與只存顯著結果。不連網。"""

import math
import random
from datetime import date, timedelta

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import Asset, FactorExposure, Price
from finance_monitor.exposures import (
    SETTLE_DAYS,
    WINDOW,
    factor_changes,
    month_ends,
    regress,
    stock_returns,
    update_exposures,
    weekly_pairs,
)
from finance_monitor.factors import FACTORS


def test_regress_matches_textbook_values():
    est = regress([1.0, 2.0, 3.0, 4.0, 5.0], [2.0, 4.1, 5.9, 8.2, 9.8])
    assert est is not None
    assert est.beta == pytest.approx(1.97)
    assert est.rho == pytest.approx(19.7 / math.sqrt(389))  # sxy / √(sxx·syy)
    assert est.t_stat == pytest.approx(est.rho * math.sqrt(3 / (1 - est.rho**2)))
    assert regress([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None  # x 沒有變異


D = date(2026, 3, 2)  # 週一
TW = [D, D + timedelta(1), D + timedelta(2), D + timedelta(3)]  # 週一到週四


def test_us_session_factor_uses_previous_us_day_and_accumulates_over_holidays():
    # 美國：上週五 100、週一休市、週二 110、週三 121
    us = [(D - timedelta(3), 100.0), (D + timedelta(1), 110.0), (D + timedelta(2), 121.0)]
    changes = factor_changes(us, TW, lagged=True, diff=False)
    assert changes[0] is None
    assert changes[1] == 0  # 台股週二：週一美國休市，沒有新資訊
    assert changes[2] == pytest.approx(math.log(1.1))  # 台股週三：美國週二
    assert changes[3] == pytest.approx(math.log(1.1))  # 台股週四：美國週三


def test_same_day_factor_and_level_difference_and_sign():
    rate = [(D, 4.00), (D + timedelta(1), 4.05), (D + timedelta(3), 3.95)]  # 週三缺資料
    changes = factor_changes(rate, TW, lagged=False, diff=True, sign=-1)
    assert changes[1] == pytest.approx(-5.0)  # 上升 5 個基點，乘上 −1
    assert changes[2] == 0
    assert changes[3] == pytest.approx(10.0)  # 週二到週四累積下降 10 個基點


def test_stock_returns_skip_suspended_days():
    stock = [(TW[0], 100.0), (TW[1], 110.0), (TW[3], 99.0)]  # 週三停牌
    assert stock_returns(stock, TW) == [None, pytest.approx(0.1), None, None]


def test_weekly_pairs_align_to_last_tw_close_on_or_before_publication():
    fridays = [date(2026, 1, 2) + timedelta(weeks=i) for i in range(4)]
    tw_dates = sorted(
        fridays[0] + timedelta(i) for i in range(28) if (fridays[0] + timedelta(i)).weekday() < 5
    )
    factor = [(f, 100.0 * (i + 1)) for i, f in enumerate(fridays)]
    stock = [(d, 50.0 + i) for i, d in enumerate(tw_dates)]
    xs, ys = weekly_pairs(factor, stock, tw_dates, window_end=fridays[2])
    assert xs == [pytest.approx(math.log(2)), pytest.approx(math.log(1.5))]  # 只到 window_end
    assert ys[0] == pytest.approx(55 / 50 - 1)


def test_month_ends_need_history_and_settling_time():
    days = [date(2025, 1, 1) + timedelta(i) for i in range(500)]
    tw_dates = [d for d in days if d.weekday() < 5]
    ends = month_ends(tw_dates, today=date(2026, 5, 5))
    assert ends[0] >= tw_dates[WINDOW]
    assert ends[-1] == date(2026, 3, 31)  # 四月底才過 5 天，還沒到 SETTLE_DAYS
    assert date(2026, 4, 30) in month_ends(
        tw_dates, today=date(2026, 4, 30) + timedelta(SETTLE_DAYS + 1)
    )


# ---------- 整合：寫入資料庫 ----------


def _seed(engine: Engine, n_days: int = 320) -> list[date]:
    """模擬資料：tw:A 跟著前一天的費半走，tw:B 跟著前一天的 VIX 反向走，tw:C 與因子無關。"""
    rng = random.Random(7)
    days = [date(2025, 1, 1) + timedelta(i) for i in range(n_days * 7 // 5 + 10)]
    tw_dates = [d for d in days if d.weekday() < 5][:n_days]
    assets = [
        ("idx:TAIEX", "index"),
        ("tw:A", "tw_stock"),
        ("tw:B", "tw_stock"),
        ("tw:C", "tw_stock"),
    ]
    assets += [(proxy, "index") for _, _, proxy in FACTORS]
    with Session(engine) as session, session.begin():
        for asset_id, kind in assets:
            session.add(
                Asset(id=asset_id, asset_type=kind, code=asset_id, name=asset_id, timezone="UTC")
            )
    levels = {proxy: 100.0 for _, _, proxy in FACTORS}
    prices = {"tw:A": 100.0, "tw:B": 100.0, "tw:C": 100.0}
    rows = []
    prev_moves = {"idx:SOX": 0.0, "idx:VIX": 0.0}
    for d in tw_dates:
        # 台股當天：吃前一天美國的變動
        prices["tw:A"] *= 1 + 0.8 * prev_moves["idx:SOX"] + rng.gauss(0, 0.005)
        prices["tw:B"] *= 1 - 0.5 * prev_moves["idx:VIX"] + rng.gauss(0, 0.005)
        prices["tw:C"] *= 1 + rng.gauss(0, 0.01)
        for proxy in levels:
            move = rng.gauss(0, 0.01)
            levels[proxy] *= math.exp(move)
            if proxy in prev_moves:
                prev_moves[proxy] = move
        rows.append({"asset_id": "idx:TAIEX", "date": d, "close": 1.0})
        rows += [{"asset_id": a, "date": d, "close": p, "adj_close": p} for a, p in prices.items()]
        rows += [
            {"asset_id": a, "date": d, "close": v} for a, v in levels.items() if a != "idx:SCFI"
        ]
    with Session(engine) as session, session.begin():
        session.execute(Price.__table__.insert(), rows)
    return tw_dates


def _exposures(engine: Engine) -> list[tuple[str, str, float, int]]:
    with Session(engine) as session:
        return [
            (e.asset_id, e.regressor_id, e.rho, e.lag_days)
            for e in session.scalars(select(FactorExposure).order_by(FactorExposure.window_end))
        ]


def test_update_exposures_finds_planted_relations_and_skips_done_versions(fresh_engine: Engine):
    tw_dates = _seed(fresh_engine)
    today = tw_dates[-1] + timedelta(days=40)
    summary = update_exposures(fresh_engine, today=today)
    assert summary.versions  # 至少有一個月份的版本
    assert "FREIGHT" in summary.skipped_factors  # SCFI 沒有資料
    rows = _exposures(fresh_engine)
    found = {(a, r) for a, r, _, _ in rows}
    assert ("tw:A", "idx:SOX") in found
    assert ("tw:B", "idx:VIX") in found
    sox = next(rho for a, r, rho, lag in rows if (a, r) == ("tw:A", "idx:SOX"))
    vix = next(rho for a, r, rho, lag in rows if (a, r) == ("tw:B", "idx:VIX"))
    assert sox > 0.5
    assert vix > 0.3  # 以因子 RISK（= −VIX）為準，所以是正的
    assert all(lag == 1 for a, r, _, lag in rows if r == "idx:SOX")
    noise = sum(a == "tw:C" for a, _, _, _ in rows)
    assert noise <= 0.25 * 8 * len(summary.versions)  # 無關的個股只會偶爾顯著

    again = update_exposures(fresh_engine, today=today)
    assert again.versions == []
    assert len(_exposures(fresh_engine)) == len(rows)
