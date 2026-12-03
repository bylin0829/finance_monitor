"""事件抽取的候選實體：名稱或別名出現在標題、摘要裡的公司、國家與機構。不連網。"""

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from finance_monitor.candidates import MAX_CANDIDATES, EntityDictionary, EntityInfo
from finance_monitor.graph import read_themes, sync_themes
from finance_monitor.universe import (
    read_agencies,
    read_companies,
    read_other_companies,
    sync_agencies,
    sync_companies,
)

DICT = EntityDictionary(
    [
        EntityInfo("NVDA", "company", "NVIDIA", ("輝達",), "NVDA"),
        EntityInfo("MU", "company", "Micron", ("美光",), "MU"),
        EntityInfo("TW2303", "company", "聯電", ("=UMC", "United Microelectronics"), None, "2303"),
        EntityInfo("FED", "agency", "聯準會", ("Federal Reserve", "=Fed")),
        EntityInfo("ai_server", "theme", "AI 伺服器", ("AI server",)),
        EntityInfo("US_RATE", "factor", "美國利率", ()),
    ]
)


def _ids(*texts: str) -> list[str]:
    return [e.id for e in DICT.candidates(*texts)]


def test_candidates_match_names_aliases_and_tickers_in_order():
    assert _ids("Fed holds rates; Nvidia slips") == ["FED", "NVDA"]
    assert _ids("UMC raises prices", "Micron and United Microelectronics") == ["TW2303", "MU"]
    assert _ids("MU shares jump") == ["MU"]


def test_candidates_respect_case_sensitive_aliases():
    assert _ids("umc fed mu") == []  # =UMC、=Fed 與代碼區分大小寫


def test_candidates_never_include_themes_or_factors():
    assert _ids("AI server demand lifts US_RATE 美國利率") == []


def test_candidates_handle_missing_summary_and_limit():
    assert _ids("Nvidia", None) == ["NVDA"]
    many = EntityDictionary([EntityInfo(f"C{i}", "company", f"Name{i}", ()) for i in range(40)])
    text = " ".join(f"Name{i}" for i in range(40))
    assert len(many.candidates(text)) == MAX_CANDIDATES


def test_label_shows_aliases_without_markers():
    assert DICT.entities["TW2303"].label() == "TW2303｜聯電（UMC、United Microelectronics）｜公司"
    assert DICT.entities["MU"].label() == "MU｜Micron（美光）｜公司"


def test_from_db_reads_checked_in_entities(fresh_engine: Engine):
    with Session(fresh_engine) as session, session.begin():
        sync_companies(session, read_companies())
        sync_agencies(session, read_agencies() + read_other_companies())
        sync_themes(session, read_themes())
    with Session(fresh_engine) as session:
        d = EntityDictionary.from_db(session)
    assert "ai_server" in d.ids("theme") and "FED" in d.ids("agency")
    ids = [e.id for e in d.candidates("Federal Reserve cuts rates; Samsung and SK hynix rally")]
    assert ids == ["FED", "SAMSUNG", "SKHYNIX"]
