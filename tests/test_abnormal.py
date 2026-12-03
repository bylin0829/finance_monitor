"""異常報酬扣除個股本身：權重推算、扣除公式、期交所權重頁解析與寫入。不連網。"""

import random
from datetime import date, timedelta

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.abnormal import (
    BETA_WINDOW,
    abnormal_returns,
    exclude_stock,
    load_abnormal_returns,
    projected_weights,
)
from finance_monitor.db.models import Asset, IndexWeight, Price
from finance_monitor.ingest.index_weights import (
    WeightSnapshot,
    parse_taiex_weights,
    store_snapshot,
)
from finance_monitor.ingest.tw_sources import FormatError

D = [date(2026, 11, 23) + timedelta(i) for i in range(5)]  # 週一到週五


def test_projected_weights_follow_price_relative_to_index():
    stock = [(d, p) for d, p in zip(D, [100, 110, 110, 121, 121], strict=True)]
    index = [(d, v) for d, v in zip(D, [1000, 1000, 1100, 1100, 1100], strict=True)]
    w = projected_weights([(D[2], 0.4)], stock, index, D)
    # 快照在 D[2]：之前的日子往回推、之後的日子往前推
    assert w[0] == pytest.approx(0.4 * (100 / 110) / (1000 / 1100))
    assert w[2] == pytest.approx(0.4)
    assert w[3] == pytest.approx(0.44)
    assert projected_weights([], stock, index, D) == [0.0] * 5  # 不在成分股


def test_projected_weights_use_latest_snapshot_on_or_before_day():
    stock = [(d, 100.0) for d in D]
    index = [(d, 1000.0) for d in D]
    w = projected_weights([(D[1], 0.3), (D[3], 0.5)], stock, index, D)
    assert w == [pytest.approx(x) for x in (0.3, 0.3, 0.3, 0.5, 0.5)]


def test_exclude_stock_removes_own_contribution():
    weights = [0.5] * 3
    market = [None, 0.02, -0.01]
    stock = [None, 0.04, None]  # 第 2 天停牌
    assert exclude_stock(market, stock, weights) == [None, pytest.approx(0.0), -0.01]
    assert exclude_stock(market, stock, [0.0] * 3)[1] == 0.02


def test_dominant_stock_keeps_its_own_news_after_exclusion():
    """個股佔大盤一半時，不扣除自身會把自己的消息當成大盤扣掉。"""
    rng = random.Random(5)
    n = BETA_WINDOW + 200
    own = [rng.gauss(0, 0.01) for _ in range(n)]
    rest = [rng.gauss(0, 0.01) for _ in range(n)]
    stock: list[float | None] = list(own)
    market: list[float | None] = [0.5 * a + 0.5 * b for a, b in zip(own, rest, strict=True)]

    def corr(xs, ys):
        pairs = [(x, y) for x, y in zip(xs, ys, strict=True) if x is not None and y is not None]
        mx = sum(x for x, _ in pairs) / len(pairs)
        my = sum(y for _, y in pairs) / len(pairs)
        sxy = sum((x - mx) * (y - my) for x, y in pairs)
        sxx = sum((x - mx) ** 2 for x, _ in pairs)
        syy = sum((y - my) ** 2 for _, y in pairs)
        return sxy / (sxx * syy) ** 0.5

    naive = abnormal_returns(stock, market)
    excluded = abnormal_returns(stock, exclude_stock(market, stock, [0.5] * n))
    assert corr(naive, own) < 0.8
    assert corr(excluded, own) > 0.99


HTML = """
<table class="table_c"><thead><tr><th>排行</th></tr></thead>
<tr><td headers=rank_a> 1</td><td headers=name_a>2330      </td><td>台積電</td>
<td>44.0187%</td><td> 3</td><td>2454      </td><td>聯發科</td><td>4.9813%</td></tr>
<tr><td> 2</td><td>2317      </td><td>鴻海</td><td>2.3840%</td>
<td>1,000</td><td>5906      </td><td>台南-KY</td><td>48.6160%</td></tr>
</table>
<P>資料日期：
    2026/11/30</P>
"""


def test_parse_taiex_weights():
    snap = parse_taiex_weights(HTML)
    assert snap.date == date(2026, 11, 30)
    assert snap.weights["2330"] == pytest.approx(0.440187)
    assert snap.weights["5906"] == pytest.approx(0.48616)  # 排名有千分位
    assert len(snap.weights) == 4


def test_parse_taiex_weights_rejects_changed_page():
    with pytest.raises(FormatError):
        parse_taiex_weights(HTML.replace("資料日期", "日期"))
    with pytest.raises(FormatError):
        parse_taiex_weights(HTML.replace("48.6160%", "8.6160%"))  # 合計不到 100%


def _add_assets(engine: Engine) -> None:
    with Session(engine) as session, session.begin():
        session.add_all(
            [
                Asset(
                    id="idx:TAIEX", asset_type="index", code="TAIEX", name="加權", timezone="UTC"
                ),
                Asset(id="idx:TPEX", asset_type="index", code="TPEX", name="櫃買", timezone="UTC"),
                Asset(
                    id="tw:2330",
                    asset_type="tw_stock",
                    code="2330",
                    name="台積電",
                    market="TWSE",
                    timezone="UTC",
                ),
                Asset(
                    id="tw:5347",
                    asset_type="tw_stock",
                    code="5347",
                    name="世界",
                    market="TPEx",
                    timezone="UTC",
                ),
            ]
        )


def test_store_snapshot_keeps_only_listed_universe_stocks(fresh_engine: Engine):
    _add_assets(fresh_engine)
    snap = WeightSnapshot(date(2026, 11, 30), {"2330": 0.44, "2317": 0.02, "5347": 0.01})
    assert store_snapshot(fresh_engine, snap) == 1  # 2317 不在股票池、5347 是上櫃
    assert store_snapshot(fresh_engine, snap) == 0  # 同一天不覆蓋
    with Session(fresh_engine) as session:
        rows = session.execute(select(IndexWeight.asset_id, IndexWeight.weight)).all()
    assert rows == [("tw:2330", 0.44)]


def test_load_abnormal_returns_excludes_listed_stock_only(fresh_engine: Engine):
    _add_assets(fresh_engine)
    rng = random.Random(9)
    days = [date(2025, 1, 1) + timedelta(i) for i in range(400)]
    tw_dates = [d for d in days if d.weekday() < 5][: BETA_WINDOW + 60]
    levels = {"tw:2330": 100.0, "rest": 100.0, "tw:5347": 50.0, "idx:TPEX": 200.0}
    rows = []
    for d in tw_dates:
        moves = {k: rng.gauss(0, 0.01) for k in levels}
        for k in levels:
            levels[k] *= 1 + moves[k]
        taiex = 0.5 * levels["tw:2330"] + 0.5 * levels["rest"]
        rows += [
            {"asset_id": "idx:TAIEX", "date": d, "close": taiex},
            {"asset_id": "idx:TPEX", "date": d, "close": levels["idx:TPEX"]},
            {"asset_id": "tw:2330", "date": d, "close": levels["tw:2330"]},
            {"asset_id": "tw:5347", "date": d, "close": levels["tw:5347"]},
        ]
    with Session(fresh_engine) as session, session.begin():
        session.execute(Price.__table__.insert(), rows)
        p, rest = levels["tw:2330"], levels["rest"]
        session.add(
            IndexWeight(
                index_id="idx:TAIEX",
                asset_id="tw:2330",
                date=tw_dates[-1],
                weight=0.5 * p / (0.5 * p + 0.5 * rest),
            )
        )
    with Session(fresh_engine) as session:
        data = load_abnormal_returns(session, {"tw:2330": "TWSE", "tw:5347": "TPEx"}, tw_dates)
    own = data.returns["tw:2330"]
    ar = data.abnormal["tw:2330"]
    tail = range(BETA_WINDOW, len(tw_dates))
    # 扣掉自己之後，大盤剩下的部分和台積電無關，β ≈ 0，AR ≈ 自己的報酬
    diffs = [abs(ar[t] - own[t]) for t in tail]
    assert sum(diffs) / len(diffs) < 0.0015  # 只剩估出來的小 β 乘上其餘大盤
    assert max(diffs) < 0.01
    assert set(data.abnormal) == {"tw:2330", "tw:5347"}
