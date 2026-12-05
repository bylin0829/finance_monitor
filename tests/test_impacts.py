"""影響映射：圖譜（主角、主題）與因子路徑的計分、時點、寫入與只新增。不連網。"""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from finance_monitor import impacts as impacts_mod
from finance_monitor.db.models import (
    Article,
    Asset,
    Event,
    EventEntity,
    EventFactor,
    FactorExposure,
    Impact,
    ImpactPath,
)
from finance_monitor.factors import sync_factors
from finance_monitor.graph import EdgeSpec, read_themes, sync_relations, sync_themes
from finance_monitor.impacts import (
    EventInput,
    compute_impacts,
    load_event,
    model_version,
    update_impacts,
)
from finance_monitor.universe import read_companies, sync_assets, sync_companies, sync_tw_companies

pytestmark = pytest.mark.db

# 台北 2026-12-05 早上；可用的因子版本是 window_end 早於 2026-11-25 的最新一版
AS_OF = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
STOCKS = [("2330", "台積電"), ("2382", "廣達"), ("2408", "南亞科"), ("2882", "國泰金")]


def _edge(from_id: str, to_id: str, rel: str, **kw) -> EdgeSpec:
    values = {
        "direction": 1,
        "weight": 0.6,
        "exposure": None,
        "evidence_from": date(2023, 1, 1),
        "verified_at": date(2026, 12, 3),
        "role": None,
        "source_note": "待確認",
    }
    return EdgeSpec(from_id, to_id, rel, **{**values, **kw})


def _exposure(asset: str, regressor: str, rho: float, t: float, end: date) -> FactorExposure:
    return FactorExposure(
        asset_id=asset,
        regressor_id=regressor,
        model="factor",
        rho=rho,
        beta=rho,
        t_stat=t,
        n=250,
        lag_days=1,
        window_end=end,
    )


@pytest.fixture
def engine(fresh_engine: Engine) -> Engine:
    tw_rows = [
        {
            "id": f"tw:{code}",
            "asset_type": "tw_stock",
            "code": code,
            "name": name,
            "market": "TWSE",
            "timezone": "Asia/Taipei",
        }
        for code, name in STOCKS
    ]
    with Session(fresh_engine) as session, session.begin():
        sync_factors(session)
        sync_companies(session, [c for c in read_companies() if c.id in {"NVDA", "MU"}])
        sync_themes(session, [t for t in read_themes() if t.id in {"memory_price", "us_tariff"}])
        sync_assets(session, sync_tw_companies(session, tw_rows))
        session.add_all(
            [
                Asset(
                    id="rate:US10Y", asset_type="rate", code="US10Y", name="美國 10 年期",
                    entity_id="US_RATE", timezone="America/New_York",
                ),
                Asset(
                    id="idx:SOX", asset_type="index", code="SOX", name="費半",
                    entity_id="SEMI", timezone="America/New_York",
                ),
            ]
        )  # fmt: skip
        sync_relations(
            session,
            [
                _edge("NVDA", "TW2382", "supplier", role="AI 伺服器組裝"),
                _edge("MU", "TW2408", "price_peer", weight=0.5),
                _edge("MU", "TW2330", "customer", weight=0.3, evidence_from=None),
                _edge("memory_price", "TW2408", "theme", weight=0.5),
                _edge("us_tariff", "TW2330", "theme", direction=-1, weight=0.5, exposure=0.2),
            ],
            date(2026, 12, 3),
        )
        old, new = date(2026, 10, 30), date(2026, 11, 30)
        session.add_all(
            [
                _exposure("tw:2882", "rate:US10Y", 0.31, 3.0, old),
                _exposure("tw:2330", "rate:US10Y", -0.2, -2.5, old),
                _exposure("tw:2408", "rate:US10Y", 0.1, 1.5, old),  # 不顯著
                _exposure("tw:2330", "idx:SOX", 0.5, 8.0, old),
                # 事件當時還沒估好的版本，不能用
                _exposure("tw:2882", "rate:US10Y", 0.9, 9.0, new),
            ]
        )
    return fresh_engine


def _event(**kw) -> EventInput:
    values = {
        "event_type": "EARN",
        "surprise": 1.0,
        "novelty": 1.0,
        "credibility": "B",
        "as_of": AS_OF,
    }
    return EventInput(**{**values, **kw})


def _scores(items) -> dict[str, float]:
    return {i.asset_id: i.score for i in items}


def test_subject_and_theme_paths(engine: Engine):
    with Session(engine) as session:
        items = compute_impacts(session, _event(subjects=("NVDA",), themes=(("memory_price", 1),)))
    # 供應商 0.6 × 曝險未知 0.5 × 可信度 B 0.8；主題曝險 0.5 × 0.5 × 0.8
    assert _scores(items) == {"tw:2382": 0.24, "tw:2408": 0.2}
    quanta, nanya = items
    assert quanta.direction == 1
    assert quanta.explain == "NVIDIA → 供應商 → 廣達（AI 伺服器組裝）"
    assert nanya.explain == "記憶體報價↑ → 主題曝險・同向 → 南亞科"
    (path,) = nanya.paths
    assert (path.relation_type, path.source_id, path.relation_id) == (
        "theme",
        "memory_price",
        4,
    )


def test_theme_direction_is_separate_from_surprise_sign(engine: Engine):
    """主角的壞消息（surprise < 0）不會反轉主題的方向：關稅加嚴對台積電仍是反向。"""
    with Session(engine) as session:
        items = compute_impacts(
            session,
            _event(
                event_type="TRADE", surprise=-1.5, subjects=("NVDA",), themes=(("us_tariff", 1),)
            ),
        )
    # NVDA → 廣達：−1.5 × 0.6 × 0.5 × 0.8；關稅 ↑ → 台積電：1.5 × (−1) × 0.5 × 0.2 × 0.8
    assert _scores(items) == {"tw:2382": -0.36, "tw:2330": -0.12}
    assert items[1].explain == "美國關稅↑ → 主題曝險・反向 → 台積電"


def test_zero_rule_paths_are_shown_but_not_scored(engine: Engine):
    with Session(engine) as session:
        # 客戶遇到 EARN 是 0：只有這條路徑的台積電不寫入
        assert _scores(compute_impacts(session, _event(subjects=("MU",)))) == {"tw:2408": 0.2}
        # 有其他路徑時，不計分的路徑留在理由裡
        items = compute_impacts(session, _event(subjects=("MU",), themes=(("us_tariff", -1),)))
    tsmc = next(i for i in items if i.asset_id == "tw:2330")
    assert tsmc.score == 0.08
    assert [p.contribution for p in tsmc.paths] == [0.08, 0.0]
    assert tsmc.explain == ("美國關稅↓ → 主題曝險・反向 → 台積電；Micron → 客戶 → 台積電（不計分）")


def test_factor_paths_use_rho_known_at_the_time(engine: Engine):
    with Session(engine) as session:
        items = compute_impacts(
            session,
            _event(
                event_type="MACRO",
                surprise=1.0,
                novelty=0.5,
                credibility="A",
                factors=(("US_RATE", 1),),
            ),
            factor_weight=0.5,
        )
    # 1 × ρ × 0.5 × 新穎度 0.5 × 可信度 A 1.0；ρ 用 10 月底那一版，南亞科不顯著
    assert _scores(items) == {"tw:2882": 0.0775, "tw:2330": -0.05}
    cathay, tsmc = items
    assert cathay.explain == "美國利率↑ → 因子曝險 → 國泰金（歷史上同向，ρ = 0.31）"
    assert tsmc.explain == "美國利率↑ → 因子曝險 → 台積電（歷史上反向，ρ = -0.20）"
    assert cathay.paths[0].relation_type == "factor" and cathay.paths[0].exposure_id == 1

    with Session(engine) as session:
        # 太早的事件：還沒有任何一版敏感度
        early = _event(
            event_type="MACRO", factors=(("US_RATE", 1),), as_of=datetime(2026, 11, 1, tzinfo=UTC)
        )
        assert compute_impacts(session, early, factor_weight=0.5) == []


def test_factor_paths_are_not_scored_by_default(engine: Engine):
    """v0.25：判斷裡因子路徑只顯示、不計分；只有因子路徑的標的沒有判斷。"""
    macro = _event(event_type="MACRO", surprise=1.0, factors=(("US_RATE", 1),))
    both = _event(
        event_type="TRADE", surprise=-1.0, themes=(("us_tariff", 1),), factors=(("SEMI", -1),)
    )
    with Session(engine) as session:
        assert compute_impacts(session, macro) == []
        (tsmc,) = compute_impacts(session, both)
    assert tsmc.score == -0.08 and tsmc.direction == -1
    assert [(p.relation_type, p.contribution) for p in tsmc.paths] == [
        ("theme", -0.08),
        ("factor", 0.0),
    ]
    assert tsmc.explain.endswith("（不計分）") and "因子曝險" in tsmc.explain


def test_paths_add_up_per_asset(engine: Engine):
    with Session(engine) as session:
        items = compute_impacts(
            session,
            _event(
                event_type="TRADE",
                surprise=-1.0,
                themes=(("us_tariff", 1),),
                factors=(("SEMI", -1),),
            ),
            factor_weight=0.5,
        )
    (tsmc,) = items
    # 關稅：1 × (−1) × 0.5 × 0.2 × 0.8 = −0.08；SEMI ↓：1 × (−1) × 0.5 × 0.5 × 0.8 = −0.2
    assert tsmc.score == -0.28 and tsmc.direction == -1
    assert [p.relation_type for p in tsmc.paths] == ["factor", "theme"]


def test_graph_time_and_evidence(engine: Engine):
    before = _event(subjects=("MU",), event_type="ORDER", as_of=datetime(2025, 6, 1, tzinfo=UTC))
    with Session(engine) as session:
        assert compute_impacts(session, before) == []  # 系統當時還不知道這些邊
        # 對照組看 evidence_from：MU → 台積電沒有 evidence_from，不列入
        old = compute_impacts(session, before, graph="evidence")
    assert _scores(old) == {"tw:2408": 0.2}


def test_no_surprise_no_impacts(engine: Engine):
    with Session(engine) as session:
        assert compute_impacts(session, _event(surprise=0.0, subjects=("NVDA",))) == []


def test_model_version_follows_settings(monkeypatch: pytest.MonkeyPatch):
    version = model_version()
    assert version.startswith("m-") and version == model_version()
    monkeypatch.setitem(impacts_mod.CREDIBILITY_COEF, "B", 0.7)
    assert model_version() != version


def _store_event(engine: Engine, *, surprise: float = 1.0, mode: str = "live") -> int:
    with Session(engine) as session, session.begin():
        url = f"https://x.com/{surprise}/{mode}"
        article = Article(
            source="gdelt/x.com", url=url, title="t", first_seen_at=AS_OF, ingest_mode=mode
        )
        session.add(article)
        session.flush()
        event = Event(
            event_type="EARN",
            summary_zh="測試",
            surprise=surprise,
            surprise_source="llm",
            novelty=1.0,
            credibility="B",
            first_article_id=article.id,
        )
        session.add(event)
        session.flush()
        session.add_all(
            [
                EventEntity(event_id=event.id, entity_id="NVDA", role="subject"),
                EventEntity(event_id=event.id, entity_id="MU", role="related"),
                EventEntity(event_id=event.id, entity_id="memory_price", role="theme", direction=1),
                EventFactor(event_id=event.id, factor_id="SEMI", direction=1),
            ]
        )
        return event.id


def test_load_event(engine: Engine):
    event_id = _store_event(engine)
    with Session(engine) as session:
        event = load_event(session, event_id)
    assert event.subjects == ("NVDA",)  # 相關實體不走圖譜
    assert event.themes == (("memory_price", 1),)
    assert event.factors == (("SEMI", 1),)
    assert event.as_of == AS_OF


def test_update_writes_once_and_rows_are_append_only(engine: Engine):
    event_id = _store_event(engine)
    _store_event(engine, surprise=0.0)  # 沒有判斷的事件
    _store_event(engine, mode="backfill")  # 回補的事件只在回測裡算，不寫入 impacts

    first = update_impacts(engine)
    assert (first.events, first.with_impacts) == (2, 1)
    with Session(engine) as session:
        rows = list(session.scalars(select(Impact).order_by(Impact.id)))
        paths = list(session.scalars(select(ImpactPath)))
    # 台積電只有因子路徑（SEMI），因子路徑不計分，所以沒有判斷
    assert {r.asset_id: r.score for r in rows} == {"tw:2382": 0.24, "tw:2408": 0.2}
    assert all(r.event_id == event_id for r in rows)
    assert {(r.confidence, r.horizon, r.model_version) for r in rows} == {
        ("low", 1, model_version())
    }
    assert rows[0].graph_as_of == AS_OF
    assert len(paths) == 2

    # 已經有這一版判斷的事件不重算；沒有判斷的事件重算一次，仍然沒有
    again = update_impacts(engine)
    assert (again.events, again.impacts) == (1, 0)
    assert update_impacts(engine, [event_id]).events == 0

    with engine.connect() as conn:
        for sql in ("UPDATE impact_paths SET contribution = 0", "DELETE FROM impact_paths"):
            with pytest.raises(DBAPIError, match="append-only"):
                conn.execute(text(sql))
