"""照抄隔夜基準：異常報酬、ADR 對應、基準係數（不論顯著與否都存）、版本與基準預測。不連網。"""

import random
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.abnormal import BETA_WINDOW, abnormal_returns, market_index_id
from finance_monitor.baseline import MODEL, RAW_MODEL, predict, update_baseline
from finance_monitor.clock import TAIPEI
from finance_monitor.db.models import Asset, FactorExposure, Price
from finance_monitor.exposures import SETTLE_DAYS, usable_window_end
from finance_monitor.universe import adr_underlyings, read_market_assets


def test_market_index_follows_exchange():
    assert market_index_id("TWSE") == "idx:TAIEX"
    assert market_index_id("TPEx") == "idx:TPEX"
    assert market_index_id(None) == "idx:TAIEX"


def test_abnormal_returns_remove_market_beta_using_only_past_days():
    rng = random.Random(1)
    market = [rng.gauss(0, 0.01) for _ in range(BETA_WINDOW + 30)]
    noise = [rng.gauss(0, 0.001) for _ in market]
    stock: list[float | None] = [1.5 * m + e for m, e in zip(market, noise, strict=True)]
    stock[BETA_WINDOW + 5] = None  # 停牌
    ar = abnormal_returns(stock, list(market))
    assert ar[:BETA_WINDOW] == [None] * BETA_WINDOW  # 前面湊不滿 β 的窗口
    assert ar[BETA_WINDOW + 5] is None
    for t in range(BETA_WINDOW, len(stock)):
        if ar[t] is not None:
            assert ar[t] == pytest.approx(noise[t], abs=0.001)

    # 第 t 天的 AR 不受 t 之後的資料影響
    later = list(stock)
    later[-1] = 0.5
    assert abnormal_returns(later, list(market))[: len(stock) - 1] == ar[:-1]


def test_adr_underlyings_from_checked_in_csv():
    mapping = adr_underlyings()
    assert mapping["tw:2330"] == "adr:TSM"
    assert set(mapping.values()) == {"adr:TSM", "adr:UMC", "adr:ASX", "adr:CHT"}


def test_tw_asset_id_only_allowed_on_adr(tmp_path: Path):
    path = tmp_path / "m.csv"
    path.write_text(
        "id,asset_type,code,name,market,timezone,entity_id,tw_asset_id,source,source_code\n"
        "idx:X,index,X,x,US,America/New_York,,tw:2330,yahoo,^x\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="tw_asset_id"):
        read_market_assets(path)


# ---------- 整合：寫入資料庫 ----------


def _seed(engine: Engine, n_days: int = 450) -> list[date]:
    """模擬資料：大盤跟著前一天的費半走；tw:A 是大盤加上前一天 ADR 的個股消息；
    tw:B 只是 1.5 倍的大盤，扣掉大盤後和隔夜指標無關。"""
    rng = random.Random(3)
    days = [date(2024, 1, 1) + timedelta(i) for i in range(n_days * 7 // 5 + 10)]
    tw_dates = [d for d in days if d.weekday() < 5][:n_days]
    assets = [
        Asset(id="idx:TAIEX", asset_type="index", code="TAIEX", name="加權", timezone="UTC"),
        Asset(id="idx:SOX", asset_type="index", code="SOX", name="費半", timezone="UTC"),
        Asset(id="idx:NDX", asset_type="index", code="NDX", name="那斯達克", timezone="UTC"),
        Asset(id="adr:X", asset_type="adr", code="X", name="X ADR", timezone="UTC"),
    ]
    assets += [
        Asset(id=a, asset_type="tw_stock", code=a, name=a, market="TWSE", timezone="UTC")
        for a in ("tw:A", "tw:B")
    ]
    with Session(engine) as session, session.begin():
        session.add_all(assets)
    us = {"idx:SOX": 100.0, "idx:NDX": 100.0, "adr:X": 100.0}
    prev = dict.fromkeys(us, 0.0)
    tw = {"idx:TAIEX": 100.0, "tw:A": 100.0, "tw:B": 100.0}
    rows = []
    for d in tw_dates:
        m = 0.7 * prev["idx:SOX"] + rng.gauss(0, 0.005)
        tw["idx:TAIEX"] *= 1 + m
        tw["tw:A"] *= 1 + m + 0.8 * prev["adr:X"] + rng.gauss(0, 0.003)
        tw["tw:B"] *= 1 + 1.5 * m + rng.gauss(0, 0.003)
        for a in us:
            prev[a] = rng.gauss(0, 0.01)
            us[a] *= 1 + prev[a]
        rows += [{"asset_id": a, "date": d, "close": v} for a, v in (tw | us).items()]
    with Session(engine) as session, session.begin():
        session.execute(Price.__table__.insert(), rows)
    return tw_dates


def _rows(engine: Engine) -> list[FactorExposure]:
    with Session(engine) as session:
        return list(session.scalars(select(FactorExposure).order_by(FactorExposure.window_end)))


def test_update_baseline_stores_every_regressor_and_finds_adr(fresh_engine: Engine):
    tw_dates = _seed(fresh_engine)
    today = tw_dates[-1] + timedelta(days=40)
    summary = update_baseline(fresh_engine, today=today, adr_of={"tw:A": "adr:X"})
    assert summary.versions
    rows = _rows(fresh_engine)
    assert {r.model for r in rows} == {MODEL, RAW_MODEL}
    assert all(r.lag_days == 1 for r in rows)
    for end in summary.versions:
        for model in (MODEL, RAW_MODEL):
            got = {
                (r.asset_id, r.regressor_id)
                for r in rows
                if r.window_end == end and r.model == model
            }
            # 不論 t 值大小都存；只有 tw:A 有 ADR
            assert got == {
                ("tw:A", "idx:SOX"),
                ("tw:A", "idx:NDX"),
                ("tw:A", "adr:X"),
                ("tw:B", "idx:SOX"),
                ("tw:B", "idx:NDX"),
            }
    assert summary.rows == {MODEL: 5 * len(summary.versions), RAW_MODEL: 5 * len(summary.versions)}
    last = summary.versions[-1]
    coef = {(r.model, r.asset_id, r.regressor_id): r for r in rows if r.window_end == last}
    assert coef[(MODEL, "tw:A", "adr:X")].rho > 0.5
    assert coef[(MODEL, "tw:A", "adr:X")].beta == pytest.approx(0.8, abs=0.15)
    # 大盤跟著費半走：原始報酬看得到，異常報酬已經扣掉大盤
    assert coef[(RAW_MODEL, "tw:B", "idx:SOX")].rho > 0.5
    assert abs(coef[(MODEL, "tw:B", "idx:SOX")].rho) < 0.2

    again = update_baseline(fresh_engine, today=today, adr_of={"tw:A": "adr:X"})
    assert again.versions == []
    assert len(_rows(fresh_engine)) == len(rows)


def _taipei(day: date, hour: int = 8) -> datetime:
    return datetime.combine(day, time(hour), tzinfo=TAIPEI)


def test_predict_uses_largest_t_and_only_versions_already_estimated(fresh_engine: Engine):
    tw_dates = _seed(fresh_engine)
    summary = update_baseline(
        fresh_engine, today=tw_dates[-1] + timedelta(days=40), adr_of={"tw:A": "adr:X"}
    )
    first, second = summary.versions[:2]
    with Session(fresh_engine) as session:
        # 版本在 window_end + SETTLE_DAYS 當天早上才估好，那天的事件只能用前一版
        assert usable_window_end(session, "baseline", _taipei(first)) is None
        assert (
            usable_window_end(session, "baseline", _taipei(second + timedelta(SETTLE_DAYS)))
            == first
        )
        assert (
            usable_window_end(session, "baseline", _taipei(second + timedelta(SETTLE_DAYS + 1)))
            == second
        )

        as_of = _taipei(second + timedelta(SETTLE_DAYS + 1))
        changes = {"adr:X": -0.02, "idx:SOX": 0.03, "idx:NDX": 0.01}
        pred = predict(session, "tw:A", as_of, changes)
        assert pred is not None
        assert pred.regressor_id == "adr:X"
        assert pred.window_end == second
        assert pred.direction == -1
        assert pred.implied == pytest.approx(pred.beta * -0.02)

        # 原始報酬那一組：tw:B 跟著大盤、也就是跟著費半走
        raw = predict(session, "tw:B", as_of, changes, model=RAW_MODEL)
        assert raw is not None and raw.direction == 1

        # ADR 沒有報價時，改用其餘指標裡 |t| 最大的
        fallback = predict(session, "tw:A", as_of, {"idx:SOX": 0.03, "idx:NDX": 0.01})
        assert fallback is not None and fallback.regressor_id in {"idx:SOX", "idx:NDX"}
        assert predict(session, "tw:A", _taipei(first), changes) is None
        with pytest.raises(ValueError):
            predict(session, "tw:A", datetime(2025, 6, 1), changes)  # noqa: DTZ001


def test_missing_model_is_filled_without_touching_existing_one(fresh_engine: Engine):
    """正式資料庫先有 baseline、後來才加 baseline_raw：只補缺的那一組。"""
    tw_dates = _seed(fresh_engine)
    today = tw_dates[-1] + timedelta(days=40)
    end = date(2025, 6, 30)
    with Session(fresh_engine) as session, session.begin():
        session.add(
            FactorExposure(
                asset_id="tw:A",
                regressor_id="idx:SOX",
                model=MODEL,
                rho=0.0,
                beta=0.0,
                t_stat=0.0,
                n=1,
                lag_days=1,
                window_end=end,
            )
        )
    summary = update_baseline(fresh_engine, today=today, adr_of={"tw:A": "adr:X"})
    assert end in summary.versions
    rows = [r for r in _rows(fresh_engine) if r.window_end == end]
    assert [r.n for r in rows if r.model == MODEL] == [1]  # 原本那一版不重算
    assert len([r for r in rows if r.model == RAW_MODEL]) == 5
