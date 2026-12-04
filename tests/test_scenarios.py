"""行事曆劇本：財報走知識圖譜、總經走因子，高於與低於預期方向相反；結果不變時不重寫。"""

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import Asset, CalendarEvent, CalendarScenario, FactorExposure
from finance_monitor.factors import sync_factors
from finance_monitor.graph import EdgeSpec, sync_relations
from finance_monitor.ingest.calendar import INDICATORS, sync_indicator
from finance_monitor.scenarios import update_scenarios
from finance_monitor.universe import read_companies, sync_assets, sync_companies, sync_tw_companies

pytestmark = pytest.mark.db

NOW = datetime.fromisoformat("2026-12-07T00:00:00+00:00")


@pytest.fixture
def calendar(fresh_engine: Engine) -> dict[str, int]:
    rows = [
        {
            "id": "tw:2382", "asset_type": "tw_stock", "code": "2382", "name": "廣達",
            "market": "TWSE", "timezone": "Asia/Taipei",
        },
        {
            "id": "tw:2882", "asset_type": "tw_stock", "code": "2882", "name": "國泰金",
            "market": "TWSE", "timezone": "Asia/Taipei",
        },
    ]  # fmt: skip
    with Session(fresh_engine) as session, session.begin():
        sync_factors(session)
        sync_companies(session, [c for c in read_companies() if c.id == "NVDA"])
        sync_assets(session, sync_tw_companies(session, rows))
        session.add(
            Asset(id="rate:US10Y", asset_type="rate", code="US10Y", name="美國 10 年期公債殖利率",
                  timezone="America/New_York", entity_id="US_RATE")
        )  # fmt: skip
        edge = EdgeSpec(
            "NVDA", "TW2382", "supplier", 1, 0.6, None, date(2025, 1, 1), date(2026, 12, 1),
            "AI 伺服器", "待確認",
        )  # fmt: skip
        sync_relations(session, [edge], date(2026, 12, 1))
        session.add(
            FactorExposure(
                asset_id="tw:2882", regressor_id="rate:US10Y", model="factor", rho=0.3, beta=0.01,
                t_stat=4.0, n=250, lag_days=1, window_end=date(2026, 10, 30),
            )
        )  # fmt: skip
        events = {
            "earn": CalendarEvent(scheduled_at=NOW + timedelta(days=2), kind="earnings",
                                  indicator="EARN:NVDA", entity_id="NVDA"),
            "cpi": CalendarEvent(scheduled_at=NOW + timedelta(days=3), kind="data",
                                 indicator="US_CPI"),
            "released": CalendarEvent(scheduled_at=NOW + timedelta(days=1), kind="data",
                                      indicator="US_NFP", actual=150.0),
            "later": CalendarEvent(scheduled_at=NOW + timedelta(days=20), kind="data",
                                   indicator="US_GDP"),
        }  # fmt: skip
        session.add_all(events.values())
        session.flush()
        return {k: v.id for k, v in events.items()}


def _scenarios(engine: Engine) -> dict[tuple[int, str], list[tuple[str, float]]]:
    result: dict[tuple[int, str], list[tuple[str, float]]] = {}
    with Session(engine) as session:
        for s in session.scalars(select(CalendarScenario).order_by(CalendarScenario.id)):
            result.setdefault((s.calendar_event_id, s.scenario), []).append((s.asset_id, s.score))
    return result


def test_scenarios_follow_graph_and_factors(fresh_engine: Engine, calendar: dict[str, int]):
    summary = update_scenarios(fresh_engine, now=NOW)
    assert summary.calendar_events == 2 and summary.written == 4
    scenarios = _scenarios(fresh_engine)
    # 只算未來 8 天、還沒公布的
    assert {cid for cid, _ in scenarios} == {calendar["earn"], calendar["cpi"]}
    (earn_up,) = scenarios[(calendar["earn"], "above")]
    (earn_down,) = scenarios[(calendar["earn"], "below")]
    assert earn_up[0] == "tw:2382" and earn_up[1] > 0 and earn_down[1] == -earn_up[1]
    # CPI 高於預期：利率上升，國泰金對利率 ρ > 0
    (cpi_up,) = scenarios[(calendar["cpi"], "above")]
    (cpi_down,) = scenarios[(calendar["cpi"], "below")]
    assert cpi_up == ("tw:2882", pytest.approx(0.3 * 0.5))
    assert cpi_down[1] == -cpi_up[1]
    with Session(fresh_engine) as session:
        explain = session.scalar(
            select(CalendarScenario.path_explain).where(
                CalendarScenario.calendar_event_id == calendar["cpi"],
                CalendarScenario.scenario == "above",
            )
        )
    assert explain.startswith("美國利率↑ → 因子曝險 → 國泰金")


def test_unchanged_scenarios_are_not_rewritten(fresh_engine: Engine, calendar: dict[str, int]):
    update_scenarios(fresh_engine, now=NOW)
    again = update_scenarios(fresh_engine, now=NOW + timedelta(hours=1))
    assert (again.written, again.unchanged) == (0, 4)
    assert all(len(rows) == 1 for rows in _scenarios(fresh_engine).values())


def test_indicators_use_at_most_two_known_factors():
    from finance_monitor.factors import FACTOR_CODES

    for ind in INDICATORS:
        assert 1 <= len(ind.factors) <= 2, ind.code
        assert all(f in FACTOR_CODES and d in (-1, 1) for f, d in ind.factors), ind.code


def test_rescheduled_event_drops_its_scenarios(fresh_engine: Engine, calendar: dict[str, int]):
    update_scenarios(fresh_engine, now=NOW)
    cpi = next(i for i in INDICATORS if i.code == "US_CPI")
    moved = NOW + timedelta(days=4)
    with Session(fresh_engine) as session, session.begin():
        assert sync_indicator(session, cpi, [moved], now=NOW) == (1, 1)
    assert calendar["cpi"] not in {cid for cid, _ in _scenarios(fresh_engine)}
