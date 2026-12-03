"""知識圖譜：版控的主題與關係表、只新增的同步、方向規則與圖譜路徑。不連網。"""

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import Asset, Entity, Relation
from finance_monitor.graph import (
    DIRECTION_RULES,
    STALE_FACTOR,
    EdgeSpec,
    graph_inputs,
    graph_paths,
    read_relations,
    read_themes,
    sync_relations,
    sync_themes,
)
from finance_monitor.universe import (
    read_companies,
    read_other_companies,
    read_universe,
    sync_assets,
    sync_companies,
    sync_tw_companies,
    tw_entity_id,
)


def _checked_in_inputs() -> tuple[set[str], set[str], dict[str, str]]:
    companies = {c.id for c in read_companies()} | {c.id for c in read_other_companies()}
    themes = {t.id for t in read_themes()}
    tw_names = {
        tw_entity_id(r["code"]): r["name"].replace("*", "")
        for r in read_universe()
        if r["asset_type"] == "tw_stock"
    }
    return companies, themes, tw_names


def test_checked_in_graph_is_valid():
    companies, themes, tw_names = _checked_in_inputs()
    edges = read_relations(companies=companies, themes=themes, tw_names=tw_names)
    assert len(edges) >= 200  # spec：約 200 條邊
    assert {c.id for c in read_companies()} <= {e.from_id for e in edges}  # 30 家大廠都有邊
    assert themes <= {e.from_id for e in edges}
    # spec 指定要建的主題
    assert {
        "memory_price",
        "panel_price",
        "chip_export_control",
        "cross_strait",
        "red_sea",
    } <= themes
    nvda_tsmc = next(e for e in edges if e.key == ("NVDA", "TW2330", "supplier"))
    assert nvda_tsmc.weight == 0.6 and nvda_tsmc.direction == 1 and nvda_tsmc.exposure is None


def test_direction_rules_match_spec_table():
    assert DIRECTION_RULES["customer"]["COMM"] == -1  # 國際供應商漲價，對台股客戶不利
    assert DIRECTION_RULES["customer"]["SUPPLY"] == 1
    assert DIRECTION_RULES["price_peer"]["CAPEX"] == -1  # 同業擴產，報價承壓
    assert DIRECTION_RULES["competitor"]["EARN"] == 0
    assert DIRECTION_RULES["competitor"]["ORDER"] == -1
    assert all(v == 1 for v in DIRECTION_RULES["supplier"].values())


HEADER = (
    "from_id,to_id,to_name,relation_type,direction,weight,exposure,evidence_from,"
    "verified_at,role,source_note\n"
)
INPUTS = {"companies": {"NVDA"}, "themes": {"memory_price"}, "tw_names": {"TW2330": "台積電"}}


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("NVDA,TW2330,台積,supplier,,,,,2026-12-03,,x", "to_name"),
        ("NVDA,TW9999,台積電,supplier,,,,,2026-12-03,,x", "to_id"),
        ("NVDA,TW2330,台積電,self,,,,,2026-12-03,,x", "relation_type"),
        ("NVDA,TW2330,台積電,supplier,-1,,,,2026-12-03,,x", "direction"),
        ("memory_price,TW2330,台積電,theme,,,,,2026-12-03,,x", "direction"),
        ("memory_price,TW2330,台積電,supplier,,,,,2026-12-03,,x", "國際大廠"),
        ("NVDA,TW2330,台積電,supplier,,,1.5,,2026-12-03,,x", "exposure"),
        ("NVDA,TW2330,台積電,supplier,,,,2026/01/01,2026-12-03,,x", "日期"),
        ("NVDA,TW2330,台積電,supplier,,,,,2026-12-03,,", "source_note"),
    ],
)
def test_invalid_relations_are_rejected(tmp_path: Path, line: str, message: str):
    path = tmp_path / "r.csv"
    path.write_text(HEADER + line + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        read_relations(path, **INPUTS)


def test_duplicate_edges_are_rejected(tmp_path: Path):
    path = tmp_path / "r.csv"
    line = "NVDA,TW2330,台積電,supplier,,,,,2026-12-03,,x\n"
    path.write_text(HEADER + line + line, encoding="utf-8")
    with pytest.raises(ValueError, match="重複"):
        read_relations(path, **INPUTS)


# ---------- 資料庫 ----------


def _seed_entities(engine: Engine) -> None:
    tw_rows = [
        {
            "id": f"tw:{code}",
            "asset_type": "tw_stock",
            "code": code,
            "name": name,
            "market": "TWSE",
            "timezone": "Asia/Taipei",
        }
        for code, name in [("2330", "台積電"), ("2382", "廣達"), ("2408", "南亞科")]
    ]
    companies = [c for c in read_companies() if c.id in {"NVDA", "MU"}]
    with Session(engine) as session, session.begin():
        sync_companies(session, companies)
        sync_themes(session, [t for t in read_themes() if t.id in {"memory_price", "us_tariff"}])
        sync_assets(session, sync_tw_companies(session, tw_rows))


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


def _relations(engine: Engine) -> list[tuple]:
    with Session(engine) as session:
        return [
            (r.from_id, r.to_id, r.relation_type, r.weight, r.valid_from, r.valid_to)
            for r in session.scalars(select(Relation).order_by(Relation.id))
        ]


def test_tw_companies_become_entities_linked_from_assets(fresh_engine: Engine):
    _seed_entities(fresh_engine)
    with Session(fresh_engine) as session:
        entity = session.get(Entity, "TW2330")
        assert entity is not None and entity.tw_code == "2330" and entity.type == "company"
        assert session.get(Asset, "tw:2330").entity_id == "TW2330"
        companies, themes, tw_names = graph_inputs(session)
    assert companies == {"NVDA", "MU"}  # 台股公司不算國際大廠
    assert themes == {"memory_price", "us_tariff"}
    assert tw_names == {"TW2330": "台積電", "TW2382": "廣達", "TW2408": "南亞科"}


def test_sync_relations_only_appends(fresh_engine: Engine):
    _seed_entities(fresh_engine)
    d1, d2, d3 = date(2026, 12, 3), date(2027, 1, 5), date(2027, 2, 1)
    a = _edge("NVDA", "TW2330", "supplier")
    b = _edge("NVDA", "TW2382", "supplier")
    with Session(fresh_engine) as session, session.begin():
        first = sync_relations(session, [a, b], d1)
    assert len(first.added) == 2

    with Session(fresh_engine) as session, session.begin():
        again = sync_relations(session, [a, b], d2)
    assert (again.added, again.changed, again.closed) == ([], [], [])

    with Session(fresh_engine) as session, session.begin():
        result = sync_relations(session, [replace(a, weight=0.8)], d3)
    assert result.changed == [a.key] and result.closed == [b.key] and result.added == []
    assert _relations(fresh_engine) == [
        ("NVDA", "TW2330", "supplier", 0.6, d1, d3),
        ("NVDA", "TW2382", "supplier", 0.6, d1, d3),
        ("NVDA", "TW2330", "supplier", 0.8, d3, None),
    ]


def test_graph_paths_follow_rules_time_and_evidence(fresh_engine: Engine):
    _seed_entities(fresh_engine)
    edges = [
        _edge("NVDA", "TW2382", "supplier", role="AI 伺服器組裝"),
        _edge("MU", "TW2408", "price_peer", weight=0.5, evidence_from=None),
        _edge("memory_price", "TW2408", "theme", weight=0.5),
        _edge("us_tariff", "TW2330", "theme", direction=-1, weight=0.5, exposure=0.2),
    ]
    with Session(fresh_engine) as session, session.begin():
        sync_relations(session, edges, date(2026, 12, 3))

    with Session(fresh_engine) as session:
        # 圖譜建立之前的事件：系統當時還不知道這些邊
        assert graph_paths(session, ["NVDA"], "EARN", date(2025, 6, 1)) == []
        # 對照組改看 evidence_from
        old = graph_paths(session, ["NVDA", "MU"], "EARN", date(2025, 6, 1), mode="evidence")
        assert [p.asset_id for p in old] == ["tw:2382"]  # MU 的邊沒有 evidence_from
        # 回測用現行圖譜：不管 valid_from
        current = graph_paths(session, ["NVDA", "MU"], "EARN", date(2025, 6, 1), mode="current")
        assert [p.asset_id for p in current] == ["tw:2382", "tw:2408"]
        with pytest.raises(ValueError, match="圖譜模式"):
            graph_paths(session, ["NVDA"], "EARN", date(2025, 6, 1), mode="today")

        now = date(2026, 12, 10)
        (nvda,) = graph_paths(session, ["NVDA"], "ORDER", now)
        assert (nvda.asset_id, nvda.direction, nvda.weight, nvda.exposure) == (
            "tw:2382",
            1,
            0.6,
            0.5,
        )
        assert nvda.explain == "NVIDIA → 供應商 → 廣達（AI 伺服器組裝）"

        (mu,) = graph_paths(session, ["MU"], "CAPEX", now)
        assert mu.direction == -1  # 同業擴產，報價承壓

        (tariff,) = graph_paths(session, ["us_tariff"], "TRADE", now)
        assert (tariff.direction, tariff.exposure) == (-1, 0.2)
        assert tariff.explain == "美國關稅 → 主題曝險・反向 → 台積電"

        (own,) = graph_paths(session, ["TW2330"], "EARN", now)
        assert (own.asset_id, own.relation_type, own.direction) == ("tw:2330", "self", 1)

        # 超過一年沒確認的邊降權
        (stale,) = graph_paths(session, ["NVDA"], "ORDER", date(2028, 1, 1))
        assert stale.weight == pytest.approx(0.6 * STALE_FACTOR)

        with pytest.raises(ValueError):
            graph_paths(session, ["NVDA"], "NEWS", now)
