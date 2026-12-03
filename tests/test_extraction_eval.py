"""事件抽取的測試集與評分。不連網。"""

from pathlib import Path

import pytest

from finance_monitor import extraction_eval
from finance_monitor.extraction import ExtractionResult
from finance_monitor.extraction_eval import (
    TESTSET_CSV,
    EvalRun,
    check_ids,
    load_testset,
    previous_best,
    report,
    save,
    score,
)
from finance_monitor.factors import FACTOR_CODES
from finance_monitor.graph import read_themes
from finance_monitor.universe import (
    read_agencies,
    read_companies,
    read_other_companies,
    read_universe,
    tw_entity_id,
)

HEADER = (
    "id,source,published_at,title,summary,relevant,event_type,subjects,related,themes,"
    "factors,surprise_sign,status,note\n"
)
ROWS = (
    "t001,gdelt/x.com,2025-01-02T00:15:00Z,Nvidia beats,,1,EARN,NVDA,TW2330,ai_server:+1,,+,"
    "已確認,\n"
    "t002,rss/fed_press,,Fed hikes,Hawkish,1,MACRO,FED,,,US_RATE:+1|RISK:-1,+,待確認,\n"
    "t003,gdelt/y.com,,Celebrity news,,0,,,,,,,已確認,\n"
)


def _known_ids() -> set[str]:
    tw = {tw_entity_id(r["code"]) for r in read_universe() if r["asset_type"] == "tw_stock"}
    return (
        {c.id for c in read_companies()}
        | {a.id for a in read_agencies() + read_other_companies()}
        | {t.id for t in read_themes()}
        | set(FACTOR_CODES)
        | tw
    )


@pytest.fixture
def items(tmp_path: Path):
    path = tmp_path / "t.csv"
    path.write_text(HEADER + ROWS, encoding="utf-8")
    return load_testset(path)


def _result(status: str = "ok", candidates=("NVDA", "TW2330"), **out) -> ExtractionResult:
    base = {
        "relevant": True,
        "event_type": "EARN",
        "entities": [
            {"entity_id": "NVDA", "role": "subject"},
            {"entity_id": "TW2330", "role": "related"},
        ],
        "themes": [{"theme_id": "ai_server", "direction": 1}],
        "factors": [],
        "surprise": 1.0,
    }
    output = {**base, **out} if status == "ok" else {"relevant": False}
    return ExtractionResult(status, "full", output, candidates=list(candidates))


def test_load_testset(items):
    t1, t2, t3 = items
    assert t1.subjects == {"NVDA"} and t1.themes == {"ai_server": 1} and t1.confirmed
    assert t1.published_at.isoformat() == "2025-01-02T00:15:00+00:00"
    assert t2.factors == {"US_RATE": 1, "RISK": -1} and not t2.confirmed
    assert t2.summary == "Hawkish"
    assert not t3.relevant and t3.event_type is None
    assert check_ids(items, {"NVDA", "TW2330", "ai_server", "FED", "US_RATE"}) == ["t002：RISK"]


def test_load_testset_rejects_bad_directions(tmp_path: Path):
    path = tmp_path / "t.csv"
    path.write_text(HEADER + ROWS.replace("ai_server:+1", "ai_server:1"), encoding="utf-8")
    with pytest.raises(ValueError, match=":\\+1 或 :-1"):
        load_testset(path)


def test_score_strict_needs_type_subjects_and_themes(items):
    t1, _, t3 = items
    assert score(t1, _result()).strict
    # 主題方向錯不影響「完全正確」，另外統計
    s = score(t1, _result(themes=[{"theme_id": "ai_server", "direction": -1}]))
    assert s.strict and s.themes and not s.theme_directions
    assert not score(t1, _result(event_type="ORDER")).strict
    assert not score(t1, _result(themes=[])).strict
    s = score(t1, _result(entities=[{"entity_id": "TW2330", "role": "subject"}]))
    assert not s.strict and not s.subjects
    assert score(t1, _result(surprise=-1)).surprise_sign is False
    # 無關的題目：判斷為無關就完全正確
    assert score(t3, _result("irrelevant")).strict
    assert not score(t3, _result()).strict
    assert not score(t1, _result("irrelevant")).relevance


def test_score_reports_subjects_missing_from_candidates(items):
    s = score(items[0], _result(candidates=("TW2330",)))
    assert s.missing_candidate == ["NVDA"]
    assert not score(items[0], ExtractionResult("invalid", "full")).strict


def test_report_save_and_history(items, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(extraction_eval, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(extraction_eval, "HISTORY_CSV", tmp_path / "history.csv")
    results = [_result(), _result("irrelevant"), _result("irrelevant")]
    run = EvalRun(
        model="claude-haiku-5-5",
        effort="low",
        mode="full",
        prompt_version="p-x",
        items=items,
        results=results,
        scores=[score(i, r) for i, r in zip(items, results, strict=True)],
        errors={},
        testset="t-1",
    )
    text = report(run)
    assert "完全正確（目標 ≥ 85%）：66.7%（2/3）" in text
    assert "t002 Fed hikes" in text and "待確認" in text
    path, row = save(run)
    assert path.exists() and len(path.read_text(encoding="utf-8").splitlines()) == 3
    assert row["strict"] == "0.6667" and row["testset"] == "t-1"
    assert previous_best("claude-haiku-5-5", "full", "t-1")["results_file"] == path.name
    assert previous_best("claude-haiku-5-5", "full", "t-1", exclude_file=path.name) is None
    assert previous_best("claude-haiku-5-5", "full", "t-2") is None


@pytest.mark.skipif(not TESTSET_CSV.exists(), reason="測試集還沒建立")
def test_checked_in_testset_is_valid():
    items = load_testset()
    assert len(items) == 100
    assert check_ids(items, _known_ids()) == []
    for item in items:
        assert len(item.subjects) <= 2 and len(item.themes) <= 2 and len(item.factors) <= 2
        if not item.relevant:
            assert not (item.subjects or item.related or item.themes or item.factors)
    assert sum(not i.relevant for i in items) >= 10  # spec：至少要有與台股無關的新聞
    assert sum(i.summary is not None for i in items) >= 20  # 「只有標題」的比較才有意義
