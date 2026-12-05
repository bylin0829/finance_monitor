"""歷史回測：時間對齊、累積報酬、樣本與基準、分組統計與報告。不連網。"""

import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from finance_monitor.abnormal import StockReturns
from finance_monitor.backtest import (
    TOTAL,
    Evidence,
    MarketData,
    Sample,
    SampleWriter,
    Stats,
    bucket_stats,
    build_samples,
    confidence_level,
    cumulative,
    drift,
    event_groups,
    group_stats,
    merge,
    reaction_day,
    render_report,
    run_backtest,
    tally_samples,
    us_closes_from,
    write_report,
)
from finance_monitor.clock import TAIPEI
from finance_monitor.db.models import (
    Article,
    Asset,
    Event,
    EventEntity,
    FactorExposure,
    Price,
)
from finance_monitor.factors import sync_factors
from finance_monitor.graph import EdgeSpec, sync_relations
from finance_monitor.impacts import AssetImpact, EventInput, PathContribution
from finance_monitor.universe import read_companies, sync_assets, sync_companies, sync_tw_companies

# 2026-12：週一 7 日到週五 11 日是台股交易日；美股 4 日（週五）、7–11 日交易
TW_DATES = [date(2026, 12, d) for d in (4, 7, 8, 9, 10, 11)]
US_CLOSES = us_closes_from([date(2026, 12, d) for d in (4, 7, 8, 9, 10, 11)])


def _tpe(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TAIPEI)


@pytest.mark.parametrize(
    ("as_of", "expected"),
    [
        # 週五美股盤中（台北週六凌晨）：週一反應，隔夜市場已完整反應
        (_tpe(5, 1), (1, "before_us_close")),
        # 週六（美股週五收盤後）：週一反應
        (_tpe(5, 12), (1, "after_us_close")),
        # 週一開盤前、美股週五收盤後
        (_tpe(7, 8, 59), (1, "after_us_close")),
        # 盤中：當天
        (_tpe(7, 9), (1, "intraday")),
        (_tpe(7, 13, 29), (1, "intraday")),
        # 收盤後：下一個交易日；台北 14:00 在美股週一收盤（台北週二 05:00）之前
        (_tpe(7, 13, 30), (2, "before_us_close")),
        (_tpe(8, 6), (2, "after_us_close")),
        # 最後一個交易日收盤後：還沒有反應日
        (_tpe(11, 14), None),
    ],
)
def test_reaction_day(as_of: datetime, expected):
    assert reaction_day(as_of, TW_DATES, US_CLOSES) == expected


def test_cumulative_and_drift():
    ar = [0.01, 0.02, None, 0.03, -0.01]
    assert cumulative(ar, 0, 2) == pytest.approx(0.03)
    assert cumulative(ar, 1, 3) is None  # 停牌
    assert cumulative(ar, 3, 3) is None  # 超出資料範圍
    open_ar = [0.005, None, None, 0.01, 0.0]
    assert drift(open_ar, ar, 3, 2) == pytest.approx(0.0)  # 0.01 + (−0.01)
    assert drift(open_ar, ar, 1, 1) is None


def _ev(n=30, days=30, hit=0.62, base=0.55, day_hit=0.62, day_base=0.55, chance=0.5) -> Evidence:
    return Evidence(n, days, hit, base, day_hit, day_base, chance)


def test_confidence_level():
    assert confidence_level(_ev()) == "high"
    assert confidence_level(_ev(base=0.65)) == "medium"  # 高不能低於基準
    assert confidence_level(_ev(day_base=0.65)) == "medium"  # 逐日也不能低於基準
    assert confidence_level(_ev(n=29, hit=0.70)) == "medium"
    assert confidence_level(_ev(days=29)) == "medium"  # 天數不足 30
    assert confidence_level(_ev(day_hit=0.58)) == "medium"  # 逐日命中率不到 60%
    assert confidence_level(_ev(n=15, days=15, hit=0.55, base=None, day_hit=0.55)) == "medium"
    assert confidence_level(_ev(n=500, days=14)) == "low"  # 幾百筆但只有幾天
    assert confidence_level(_ev(day_hit=0.54)) == "low"
    assert confidence_level(_ev(n=14, hit=0.90)) == "low"
    assert confidence_level(_ev(n=40, hit=0.54)) == "low"
    assert confidence_level(_ev(n=0, days=0, hit=None, day_hit=None)) == "low"
    # 隨機基準：命中率要比它高 10（高）、5（中）個百分點
    assert confidence_level(_ev(chance=0.52)) == "high"
    assert confidence_level(_ev(chance=0.53)) == "medium"
    assert confidence_level(_ev(chance=0.57)) == "medium"
    assert confidence_level(_ev(chance=0.58)) == "low"  # 62% 幾乎全靠看空的比例
    assert confidence_level(_ev(chance=None)) == "low"


def test_day_weighted_hit_rate():
    """同一天的樣本先算當天的命中率，每天的權重相同。"""
    st = Stats()
    for i in range(4):  # 12-08：4 檔都中
        st.add(_sample(asset_id=f"tw:{i}"))
    st.add(_sample(day=date(2026, 12, 9), car={1: -0.01, 3: None, 5: None}))  # 12-09：沒中
    assert (st.system.n, st.days) == (5, 2)
    assert st.system.rate == pytest.approx(0.8) and st.day_hit == pytest.approx(0.5)
    assert st.day_baseline_hit == pytest.approx(0.5)


def test_chance_rate_follows_direction_mix():
    """隨機基準：看多比例 × 上漲比例 + 看空比例 × 下跌比例。"""
    st = Stats()
    up, down = {1: 0.01, 3: None, 5: None}, {1: -0.01, 3: None, 5: None}
    for i in range(8):  # 一律看空，10 筆裡 8 筆下跌：命中 80%，但隨機基準也是 80%
        st.add(_sample(asset_id=f"tw:{i}", direction=-1, car=down))
    for i in range(8, 10):
        st.add(_sample(asset_id=f"tw:{i}", direction=-1, car=up))
    assert st.system.rate == pytest.approx(0.8) and st.long_share == 0
    assert st.chance == pytest.approx(0.8) and st.evidence.lift == pytest.approx(0)
    st.add(_sample(asset_id="tw:x", direction=1, car={1: 0.0, 3: None, 5: None}))  # 平盤兩邊都不算
    assert st.chance == pytest.approx((1 / 11) * (2 / 11) + (10 / 11) * (8 / 11))


def test_event_groups_sum_paths_within_a_group():
    impact = AssetImpact(
        "tw:2330",
        0.3,
        [
            PathContribution("supplier", "NVDA", 0.24, "a"),
            PathContribution("supplier", "AMD", 0.12, "b"),
            PathContribution("theme", "us_tariff", -0.06, "c"),
            PathContribution("factor", "SEMI", 0.0, "d"),
            PathContribution("customer", "MU", 0.0, "e"),
        ],
    )
    assert event_groups([impact]) == [
        ("tw:2330", TOTAL, 0.3),
        ("tw:2330", "supplier", pytest.approx(0.36)),
        ("tw:2330", "theme", -0.06),
    ]


# ---------- 樣本 ----------


def _assets(engine: Engine) -> None:
    with Session(engine) as session, session.begin():
        session.add_all(
            [
                Asset(id=a, asset_type="tw_stock", code=a, name=a, market="TWSE", timezone="UTC")
                for a in ("tw:A", "tw:B")
            ]
            + [
                Asset(id=a, asset_type="index", code=a, name=a, timezone="UTC")
                for a in ("idx:SOX", "idx:NDX")
            ]
        )


def _coef(asset: str, regressor: str, beta: float, t: float, model: str, end: date):
    return FactorExposure(
        asset_id=asset, regressor_id=regressor, model=model, rho=beta, beta=beta, t_stat=t,
        n=250, lag_days=1, window_end=end,
    )  # fmt: skip


def _market() -> MarketData:
    n = len(TW_DATES)
    ar_a = [0.01, 0.02, -0.01, 0.0, 0.03, 0.01]
    ar_b = [0.0, -0.02, 0.01, -0.01, 0.0, 0.0]
    return MarketData(
        tw_dates=TW_DATES,
        us_closes=US_CLOSES,
        stocks=StockReturns(
            returns={"tw:A": [0.02] * n, "tw:B": [-0.01] * n},
            abnormal={"tw:A": ar_a, "tw:B": ar_b},
            open_abnormal={"tw:A": [0.005] * n, "tw:B": [None] * n},
        ),
        changes={"idx:SOX": [None, 0.01, -0.02, 0.0, 0.01, 0.01], "idx:NDX": [None] * n},
    )


def test_build_samples(fresh_engine: Engine):
    _assets(fresh_engine)
    with Session(fresh_engine) as session, session.begin():
        session.add_all(
            [
                # 事件時（台北 12-08）可用的是 window_end 早於 11-28 的版本
                _coef("tw:A", "idx:SOX", 0.5, 3.0, "baseline", date(2026, 10, 30)),
                _coef("tw:A", "idx:NDX", 0.9, 9.0, "baseline", date(2026, 10, 30)),  # 沒有變動
                _coef("tw:A", "idx:SOX", 1.2, 5.0, "baseline_raw", date(2026, 10, 30)),
                _coef("tw:A", "idx:SOX", -9.0, 9.0, "baseline", date(2026, 11, 30)),  # 太新
            ]
        )
    event = EventInput("EARN", 1.0, 1.0, "B", _tpe(7, 15), subjects=("NVDA",))
    intraday = EventInput("ORDER", 1.0, 1.0, "B", _tpe(8, 10), subjects=("NVDA",))
    impacts = {
        1: [
            AssetImpact("tw:A", 0.24, [PathContribution("supplier", "NVDA", 0.24, "x")]),
            AssetImpact("tw:B", -0.1, [PathContribution("factor", "SEMI", -0.1, "y")]),
        ],
        2: [AssetImpact("tw:A", 0.1, [PathContribution("supplier", "NVDA", 0.1, "x")])],
    }
    cutoff = _tpe(8, 0)
    with Session(fresh_engine) as session:
        samples = build_samples(session, [(1, event), (2, intraday)], impacts, _market(), cutoff)

    by_key = {(s.event_id, s.asset_id, s.group): s for s in samples}
    a = by_key[(1, "tw:A", "supplier")]
    # 週一收盤後的新聞 → 週二（位置 2）反應
    assert (a.day, a.bucket, a.direction) == (date(2026, 12, 8), "before_us_close", 1)
    assert a.car[1] == -0.01 and a.car[3] == pytest.approx(0.02) and a.car[5] is None
    assert a.drift[3] == pytest.approx(0.005 + 0.0 + 0.03)
    assert a.raw == 0.02
    # 基準用 SOX（NDX 沒有變動資料）：0.5 × (−0.02) < 0；原始報酬基準 1.2 × (−0.02) < 0
    assert (a.baseline, a.baseline_raw) == (-1, -1)
    assert a.period == "calibration"
    b = by_key[(1, "tw:B", "factor:SEMI")]
    assert (b.direction, b.baseline, b.drift[3]) == (-1, 0, None)  # tw:B 沒有基準係數
    assert {s.group for s in samples if s.event_id == 1} == {TOTAL, "supplier", "factor:SEMI"}
    # 週二盤中的事件和週一晚上的事件同一天反應：tw:A 重疊，tw:B 沒有
    c = by_key[(2, "tw:A", "supplier")]
    assert (c.bucket, c.day, c.period) == ("intraday", date(2026, 12, 8), "validation")
    assert a.overlap and c.overlap and not b.overlap
    # 淨方向只算非盤中的 total：tw:A 是 +0.24（盤中的 +0.1 不算），tw:B 是 −0.1
    assert (a.net, c.net, b.net) == (1, 1, -1)


def _sample(**kw) -> Sample:
    values = {
        "event_id": 1, "event_type": "EARN", "as_of": _tpe(7, 15), "bucket": "after_us_close",
        "day": date(2026, 12, 8), "asset_id": "tw:A", "group": "supplier", "direction": 1,
        "value": 0.2, "car": {1: 0.01, 3: 0.02, 5: None}, "drift": {3: -0.01, 5: None},
        "raw": 0.01, "baseline": 1, "baseline_raw": -1, "period": "calibration",
    }  # fmt: skip
    return Sample(**{**values, **kw})


def test_stats_use_net_direction_per_stock_day():
    """同一檔個股、同一個反應日的事件先加總：整體用淨方向，分組只取和淨方向一致的。"""
    day2 = {"day": date(2026, 12, 9), "period": "validation"}
    samples = [
        # 12-08 的 tw:A：EARN +0.2、+0.1，MACRO −0.05 → 淨方向 +
        _sample(group=TOTAL, value=0.2, net=1),
        _sample(value=0.2, net=1),
        _sample(event_id=2, event_type="MACRO", group=TOTAL, value=-0.05, direction=-1, net=1),
        _sample(event_id=2, event_type="MACRO", group="factor:SEMI", value=-0.05, direction=-1,
                net=1),
        _sample(event_id=3, group=TOTAL, value=0.1, net=1),
        _sample(event_id=3, value=0.1, net=1),
        # 盤中：不算淨方向，也不列入分組，只在新聞時間的分組裡
        _sample(event_id=4, group=TOTAL, bucket="intraday", value=-1.0, direction=-1, net=1),
        # 沒有基準預測、沒有報酬：不列入
        _sample(event_id=1, asset_id="tw:B", group=TOTAL, baseline=0, net=1),
        _sample(event_id=1, asset_id="tw:C", group=TOTAL, car={1: None, 3: None, 5: None}, net=1),
        # 12-09 的 tw:A：淨方向 −，報酬 +0.01 → 沒中
        _sample(event_id=5, group=TOTAL, value=-0.1, direction=-1, net=-1, **day2),
        _sample(event_id=5, value=-0.1, direction=-1, net=-1, **day2),
    ]  # fmt: skip
    tally = tally_samples(samples)
    overall = tally.overall
    assert (overall.system.n, overall.system.hits, overall.baseline.hits) == (2, 1, 2)
    assert (overall.calibration.hits, overall.validation.n, overall.validation.hits) == (1, 1, 0)

    stats = group_stats(samples)
    assert list(stats) == [("EARN", "supplier"), ("EARN", TOTAL)]  # MACRO 和淨方向相反
    st = stats[("EARN", "supplier")]
    assert (st.system.n, st.system.hits, st.baseline.hits) == (2, 1, 2)  # 12-08 合成一筆
    assert (st.car3.n, st.car3.hits, st.drift3.hits) == (2, 1, 1)
    assert (st.raw_baseline.n, st.raw_baseline.hits) == (2, 0)
    assert (st.raw_system.n, st.raw_system.hits) == (2, 1)  # 原始報酬 +0.01：12-08 中、12-09 沒中
    assert st.confidence == "low"

    buckets = bucket_stats(samples)
    assert (buckets["after_us_close"].system.n, buckets["after_us_close"].system.hits) == (2, 1)
    assert (buckets["intraday"].system.n, buckets["intraday"].system.hits) == (1, 0)


def test_merge_drops_zero_sum():
    merged = merge([_sample(value=0.1), _sample(event_id=2, value=-0.1, direction=-1)])
    assert merged.direction == 0 and merged.value == 0


# ---------- 端到端 ----------


def _weekdays(start: date, n: int) -> list[date]:
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _seed_history(engine: Engine) -> list[date]:
    tw_rows = [
        {
            "id": "tw:2382", "asset_type": "tw_stock", "code": "2382", "name": "廣達",
            "market": "TWSE", "timezone": "Asia/Taipei",
        },
        {
            "id": "idx:TAIEX", "asset_type": "index", "code": "TAIEX", "name": "加權指數",
            "market": "TWSE", "timezone": "Asia/Taipei",
        },
    ]  # fmt: skip
    days = _weekdays(date(2026, 3, 2), 200)
    with Session(engine) as session, session.begin():
        sync_factors(session)
        sync_companies(session, [c for c in read_companies() if c.id == "NVDA"])
        sync_assets(session, sync_tw_companies(session, tw_rows[:1]) + tw_rows[1:])
        session.add_all(
            [
                Asset(id=a, asset_type="index", code=a, name=a, timezone="America/New_York")
                for a in ("idx:SOX", "idx:NDX")
            ]
        )
        sync_relations(
            session,
            [
                EdgeSpec(
                    "NVDA",
                    "TW2382",
                    "supplier",
                    1,
                    0.6,
                    None,
                    date(2025, 1, 1),
                    date(2026, 12, 3),
                    None,
                    "待確認",
                )
            ],  # fmt: skip
            date(2026, 12, 3),
        )
        for i, d in enumerate(days):
            m = 100 * math.exp(0.01 * math.sin(i))
            s = 50 * math.exp(0.02 * math.sin(i) + 0.01 * math.cos(3 * i))
            for asset_id, close in (("idx:TAIEX", m), ("tw:2382", s)):
                session.add(Price(asset_id=asset_id, date=d, open=close * 0.995, close=close))
            for asset_id in ("idx:SOX", "idx:NDX"):
                session.add(Price(asset_id=asset_id, date=d, close=200 + math.sin(i / 2)))
        session.add(_coef("tw:2382", "idx:SOX", 0.4, 3.0, "baseline", days[100]))
        session.add(_coef("tw:2382", "idx:SOX", 0.8, 3.0, "baseline_raw", days[100]))
        # 回補的新聞與事件：NVDA 財報（在第 170 個交易日的台北晚上）
        as_of = datetime.combine(days[170], datetime.min.time(), TAIPEI) + timedelta(hours=22)
        article = Article(
            source="gdelt/x.com", url="https://x.com/1", title="NVIDIA beats",
            first_seen_at=as_of, ingest_mode="backfill",
        )  # fmt: skip
        session.add(article)
        session.flush()
        event = Event(
            event_type="EARN", summary_zh="x", surprise=1.0, surprise_source="llm", novelty=1.0,
            credibility="B", first_article_id=article.id,
        )  # fmt: skip
        session.add(event)
        session.flush()
        session.add(EventEntity(event_id=event.id, entity_id="NVDA", role="subject"))
    return days


@pytest.mark.db
def test_run_backtest_end_to_end(fresh_engine: Engine, tmp_path: Path):
    days = _seed_history(fresh_engine)
    out = tmp_path / "bt"
    seen: list[tuple[str, Sample]] = []
    with SampleWriter(out / "samples.csv") as writer:

        def sink(graph: str, sample: Sample) -> None:
            seen.append((graph, sample))
            writer.write(graph, sample)

        bt = run_backtest(fresh_engine, sink=sink)
    assert bt.events == 1 and [r.graph for r in bt.results] == ["current", "evidence"]
    current, evidence = bt.results
    assert current.events_with_impacts == 1
    s = next(s for g, s in seen if g == "current" and s.group == "supplier")
    assert s.day == days[171] and s.direction == 1 and s.car[1] is not None
    assert s.baseline != 0 and s.baseline_raw != 0 and s.drift[5] is not None
    assert evidence.events_with_impacts == 1  # evidence_from 2025-01-01 早於事件
    assert ("EARN", "supplier") in current.groups
    assert current.overall.system.n == 1
    assert current.samples + evidence.samples == len(seen)

    # 沒有事件的期間
    empty = run_backtest(fresh_engine, start=datetime(2030, 1, 1, tzinfo=UTC))
    assert empty.events == 0 and empty.results == []

    write_report(bt, out)
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "現行圖譜" in report and "| EARN | supplier | 1 |" in report
    assert "### 整體" in report
    lines = (out / "samples.csv").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 + len(seen)
    assert "樣本不足" in render_report(bt)
