"""外資籌碼觀察：布局訊號、排行、歷史驗證、警示與 API。資料是合成的，不連網。

情境（60 個交易日、四檔個股）：
- 1101（上市）：最近 20 天中 15 天小量買超、持股比率慢慢上升、股價不動 → 布局候選
- 2330（上市）：每天大買、每天都是買超第一名、股價天天漲 → 不是（已反映、不低調）
- 1102（上市）：外資沒有動作、股價不動
- 8069（上櫃）：外資天天賣超
"""

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from finance_monitor.api.app import create_app
from finance_monitor.config import Settings
from finance_monitor.db.models import FlowAlert
from finance_monitor.flow_alerts import DISCLAIMER, run_flow_alerts, watchlist_codes
from finance_monitor.foreign_eval import evaluate, forward_returns, render, spread_of
from finance_monitor.foreign_flows import (
    Rules,
    candidates,
    compute_features,
    load_panel,
    ranking,
    signal_day,
    signal_of,
)
from finance_monitor.ingest.chip_sources import Flow, Holding, Quote
from finance_monitor.ingest.chips import store

# 只有 4 檔個股，「買超前 30 名」人人有份；改成前 1 名才分得出誰低調
RULES = Rules(top_n=1)
N_DAYS = 60


def _weekdays(start: date, n: int) -> list[date]:
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


DAYS = _weekdays(date(2026, 9, 1), N_DAYS)
LAST = DAYS[-1]


def _seed(engine: Engine) -> None:
    for i, day in enumerate(DAYS):
        recent = i >= N_DAYS - 20
        tsmc = 100 * 1.01**i
        quotes = [
            Quote("1101", "台泥", 100, 100, 100, 100, 100, None, 200_000, 20_000_000),
            Quote("2330", "台積電", tsmc / 1.01, tsmc, tsmc / 1.01, tsmc, round(tsmc / 1.01, 4),
                  None, 1_000_000, tsmc * 1_000_000),
            Quote("1102", "亞泥", 50, 50, 50, 50, 50, None, 400_000, 20_000_000),
        ]  # fmt: skip
        # 1101：最近 20 天裡有 15 天買超 20,000 股，其他 5 天賣 5,000 股
        stealth = (20_000 if i % 4 else -5_000) if recent else 0
        flows = [
            Flow("1101", "台泥", max(stealth, 0), max(-stealth, 0), stealth, 0, 0, 0, stealth),
            Flow("2330", "台積電", 300_000, 0, 300_000, 0, 0, 0, 300_000),
        ]
        holdings = [
            Holding("1101", "台泥", 10_000_000, 0, 0.10 + (0.0005 * (i - 40) if recent else 0), 1),
            Holding("2330", "台積電", 10_000_000, 0, 0.70, 1),
            Holding("1102", "亞泥", 10_000_000, 0, 0.05, 1),
        ]
        store(engine, "TWSE", "quotes", day, quotes)
        store(engine, "TWSE", "flows", day, flows)
        store(engine, "TWSE", "holdings", day, holdings)
        store(engine, "TPEx", "quotes", day, [
            Quote("8069", "元太", 200, 200, 200, 200, 200, 200, 100_000, 20_000_000)
        ])  # fmt: skip
        store(
            engine,
            "TPEx",
            "flows",
            day,
            [Flow("8069", "元太", 0, 10_000, -10_000, 0, 0, 0, -10_000)],
        )
        store(engine, "TPEx", "holdings", day, [Holding("8069", "元太", 1_000_000, 0, 0.2, 1)])


@pytest.fixture
def seeded(fresh_engine: Engine) -> Engine:
    _seed(fresh_engine)
    return fresh_engine


pytestmark = pytest.mark.db


def test_stealth_buyer_is_the_only_candidate(seeded: Engine):
    with Session(seeded) as s:
        panel = load_panel(s)
    features = compute_features(panel, RULES)
    assert signal_day(features) == LAST
    found = candidates(features, panel, LAST)
    assert [c.code for c in found] == ["1101"]
    signal = found[0]
    assert signal.met == 5 and signal.net_sum == 15 * 20_000 - 5 * 5_000
    details = {c.key: c.detail for c in signal.conditions}
    assert "20 個交易日中 15 天買超" in details["buy_days"]
    assert "10.00% → 10.95%" in details["ratio"]

    tsmc = signal_of(features, panel, LAST, "2330")
    met = {c.key: c.met for c in tsmc.conditions}
    assert not tsmc.candidate and met["buy_days"] and not met["flat"] and not met["quiet"]
    # 2330 的報酬：參考價是前一天收盤，日報酬 1%
    assert panel.ret["2330"].dropna().round(6).eq(0.01).all()


def test_ranking(seeded: Engine):
    with Session(seeded) as s:
        panel = load_panel(s)
    buy = ranking(panel, LAST, 5, side="buy")
    assert [r.code for r in buy] == ["2330", "1101"]
    assert buy[0].net == 5 * 300_000 and buy[0].ret == pytest.approx(1.01**5 - 1, rel=1e-4)
    sell = ranking(panel, LAST, 5, side="sell")
    assert [r.code for r in sell] == ["8069"]
    assert ranking(panel, LAST, 5, side="buy", market="TPEx") == []
    # 1102 外資沒有交易：當天抓過買賣超，所以是 0 不是缺值
    assert panel.net.loc[LAST, "1102"] == 0


def test_forward_returns_enter_at_next_open():
    days = pd.Index(_weekdays(date(2026, 1, 5), 4))
    close = pd.DataFrame({"A": [10.0, 11.0, 12.1, 13.31]}, index=days)
    open_ = pd.DataFrame({"A": [10.0, 10.0, 11.0, 12.1]}, index=days)
    ret = close.pct_change()

    class P:
        pass

    p = P()
    p.close, p.open, p.ret = close, open_, ret
    fwd = forward_returns(p, 2)
    # 第 0 天的訊號：第 1 天開盤 10 → 第 2 天收盤 12.1
    assert fwd.iloc[0, 0] == pytest.approx(0.21)
    assert np.isnan(fwd.iloc[2, 0])


def test_evaluate_runs_and_compares_groups(seeded: Engine):
    with Session(seeded) as s:
        panel = load_panel(s)
    result = evaluate(panel, RULES)
    # 布局候選最後幾天才出現，還沒有事後報酬；其他組有樣本
    assert result.stats[("candidate", 5, "all")].samples == 0
    assert result.stats[("top_buy", 5, "all")].samples > 0
    report = render(result)
    assert "布局候選" in report and "隨機基準" in report
    assert "組間差" in report


def test_spread_is_daily_difference_of_group_means():
    days = [date(2026, 1, d) for d in (5, 6, 7, 8)]
    excess = pd.DataFrame(
        {"A": [0.03, 0.01, 0.02, np.nan], "B": [0.01, 0.00, 0.03, 0.01], "C": [-0.01] * 4},
        index=days,
    )
    a = pd.DataFrame({"A": True, "B": True, "C": False}, index=days)
    b = pd.DataFrame({"A": False, "B": False, "C": True}, index=days)
    sp = spread_of(a, b, excess, days, horizon=1)
    # 每天 A、B 的平均 − C：0.03、0.015、0.035、0.02
    assert sp.days == 4
    assert sp.mean == pytest.approx(0.025)
    assert sp.positive == 1.0
    assert sp.t is not None and sp.t > 0


def test_flow_alerts_send_once(seeded: Engine):
    class FakeSender:
        recipient = "me@example.com"

        def __init__(self, error=None):
            self.sent, self.error = [], error

        def send(self, subject, body):
            if self.error:
                raise self.error
            self.sent.append((subject, body))

    settings = Settings(alert_watchlist="1101, tw:2330, 9999")
    assert watchlist_codes(settings.alert_watchlist) == ["1101", "2330", "9999"]

    failing = FakeSender(OSError("smtp down"))
    summary = run_flow_alerts(seeded, settings, sender=failing, today=LAST, rules=RULES)
    assert summary.pending == 1 and summary.sent == 0 and "寄信失敗" in summary.skipped

    sender = FakeSender()
    summary = run_flow_alerts(seeded, settings, sender=sender, today=LAST, rules=RULES)
    assert summary.sent == 1
    subject, body = sender.sent[0]
    assert "台泥（1101）" in subject and "✔ 持續買超" in body and DISCLAIMER in body
    assert "買進" not in body.replace("買進股數", "")

    again = run_flow_alerts(seeded, settings, sender=sender, today=LAST, rules=RULES)
    assert again.pending == 0
    stale = run_flow_alerts(seeded, settings, sender=sender, today=LAST + timedelta(days=30))
    assert stale.pending == 0
    with Session(seeded) as s:
        assert s.scalar(select(func.count()).select_from(FlowAlert)) == 1


def test_api(seeded: Engine):
    client = TestClient(create_app(seeded))
    rank = client.get("/api/foreign/rank", params={"days": 5}).json()
    assert rank["day"] == LAST.isoformat() and rank["rows"][0]["code"] == "2330"
    sell = client.get("/api/foreign/rank", params={"days": 1, "side": "sell"}).json()
    assert [r["code"] for r in sell["rows"]] == ["8069"]
    assert client.get("/api/foreign/rank", params={"side": "hold"}).status_code == 422

    acc = client.get("/api/foreign/accumulation").json()
    assert acc["rules"]["window"] == 20 and isinstance(acc["candidates"], list)

    stock = client.get("/api/foreign/stocks/1101").json()
    assert len(stock["series"]) == N_DAYS and stock["signal"]["code"] == "1101"
    assert stock["series"][-1]["foreign_ratio"] == pytest.approx(0.1095)
    assert client.get("/api/foreign/stocks/9999").status_code == 404
