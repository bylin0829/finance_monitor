"""網站後端：事件流、事件詳情（含事後結果與重疊）、個股頁、行事曆、覆核。不連網。"""

import math
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.api.app import create_app
from finance_monitor.clock import TAIPEI, taipei_today, utc_now
from finance_monitor.db.models import (
    Article,
    Asset,
    CalendarEvent,
    CalendarScenario,
    Event,
    EventArticle,
    EventEntity,
    FactorExposure,
    Impact,
    OvernightSnapshot,
    Price,
    Review,
)
from finance_monitor.factors import sync_factors
from finance_monitor.graph import EdgeSpec, sync_relations
from finance_monitor.impacts import model_version, update_impacts
from finance_monitor.universe import read_companies, sync_assets, sync_companies, sync_tw_companies

pytestmark = pytest.mark.db


def _weekdays(start: date, n: int) -> list[date]:
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _event(session: Session, url: str, at: datetime, summary: str) -> int:
    article = Article(source="gdelt/x.com", url=url, title=summary, first_seen_at=at)
    session.add(article)
    session.flush()
    event = Event(
        event_type="EARN", summary_zh=summary, surprise=1.0, surprise_source="llm", novelty=1.0,
        credibility="B", first_article_id=article.id,
    )  # fmt: skip
    session.add(event)
    session.flush()
    session.add(EventEntity(event_id=event.id, entity_id="NVDA", role="subject"))
    session.add(EventArticle(event_id=event.id, article_id=article.id))
    return event.id


@pytest.fixture
def seeded(fresh_engine: Engine) -> dict:
    """廣達 200 個交易日的行情（到大約 3 週前），NVIDIA → 廣達的邊，三個即時事件：
    前兩個同一天反應（重疊），第三個單獨。"""
    days = _weekdays(taipei_today() - timedelta(days=300), 200)
    rows = [
        {
            "id": "tw:2382", "asset_type": "tw_stock", "code": "2382", "name": "廣達",
            "market": "TWSE", "timezone": "Asia/Taipei",
        },
        {
            "id": "idx:TAIEX", "asset_type": "index", "code": "TAIEX", "name": "加權指數",
            "market": "TWSE", "timezone": "Asia/Taipei",
        },
    ]  # fmt: skip
    with Session(fresh_engine) as session, session.begin():
        sync_factors(session)
        sync_companies(session, [c for c in read_companies() if c.id == "NVDA"])
        sync_assets(session, sync_tw_companies(session, rows[:1]) + rows[1:])
        session.add_all(
            [
                Asset(id=a, asset_type="index", code=a, name=a, timezone="America/New_York")
                for a in ("idx:SOX", "idx:NDX")
            ]
        )
        edge = EdgeSpec(
            "NVDA", "TW2382", "supplier", 1, 0.6, None, date(2025, 1, 1), days[0], "AI 伺服器",
            "待確認",
        )  # fmt: skip
        sync_relations(session, [edge], days[0])
        for i, d in enumerate(days):
            m = 100 * math.exp(0.01 * math.sin(i))
            s = 50 * math.exp(0.02 * math.sin(i) + 0.01 * math.cos(3 * i))
            for asset_id, close in (("idx:TAIEX", m), ("tw:2382", s)):
                session.add(Price(asset_id=asset_id, date=d, open=close * 0.995, close=close))
            for asset_id in ("idx:SOX", "idx:NDX"):
                session.add(Price(asset_id=asset_id, date=d, close=200 + math.sin(i / 2)))
        session.add(
            FactorExposure(
                asset_id="tw:2382", regressor_id="idx:SOX", model="baseline", rho=0.4, beta=0.4,
                t_stat=3.0, n=250, lag_days=1, window_end=days[100],
            )
        )  # fmt: skip

        def evening(i: int) -> datetime:
            return datetime.combine(days[i], datetime.min.time(), TAIPEI) + timedelta(hours=22)

        first = _event(session, "https://x.com/1", evening(170), "輝達財報")
        second = _event(session, "https://x.com/2", evening(170) + timedelta(hours=1), "輝達追蹤")
        third = _event(session, "https://x.com/3", evening(180), "輝達新品")

        now = utc_now()
        cpi = CalendarEvent(
            scheduled_at=now + timedelta(days=2), kind="data", indicator="US_CPI",
            consensus=0.3, previous=0.2,
        )  # fmt: skip
        earn = CalendarEvent(
            scheduled_at=now + timedelta(days=3), kind="earnings", indicator="EARN:NVDA",
            entity_id="NVDA",
        )  # fmt: skip
        later = CalendarEvent(
            scheduled_at=now + timedelta(days=30), kind="data", indicator="US_GDP"
        )
        session.add_all([cpi, earn, later])
        session.flush()
        session.add(
            CalendarScenario(
                calendar_event_id=cpi.id, scenario="above", asset_id="tw:2382", score=-0.2,
                path_explain="美國利率↑ → 因子曝險 → 廣達",
            )
        )  # fmt: skip
        ids = {"first": first, "second": second, "third": third, "cpi": cpi.id}
    update_impacts(fresh_engine)
    return {"days": days, **ids}


@pytest.fixture
def client(fresh_engine: Engine) -> TestClient:
    return TestClient(create_app(fresh_engine))


def test_status(seeded: dict, client: TestClient):
    body = client.get("/api/status").json()
    assert body["model_version"] == model_version()
    assert body["latest_price_date"] == seeded["days"][-1].isoformat()
    assert body["events_24h"] == 0


def test_event_feed(seeded: dict, client: TestClient):
    page = client.get("/api/events").json()
    assert page["total"] == 3
    newest, *_ = page["events"]
    assert newest["id"] == seeded["third"] and newest["summary_zh"] == "輝達新品"
    assert newest["article"]["url"] == "https://x.com/3" and newest["article_count"] == 1
    (impact,) = newest["impacts"]
    assert (impact["code"], impact["name"], impact["direction"], impact["confidence"]) == (
        "2382",
        "廣達",
        1,
        "low",
    )
    assert impact["path_explain"] == "NVIDIA → 供應商 → 廣達（AI 伺服器）"
    assert impact["paths"] == [] and impact["reflection"] is None
    outcome = impact["outcome"]
    assert outcome["day"] == seeded["days"][181].isoformat()
    assert outcome["car1"] is not None and outcome["baseline"] != 0 and not outcome["overlap"]

    assert (
        client.get("/api/events", params={"limit": 1, "offset": 1}).json()["events"][0]["id"]
        == seeded["second"]
    )
    assert client.get("/api/events", params={"event_type": "MACRO"}).json()["total"] == 0
    assert client.get("/api/events", params={"min_confidence": "high"}).json()["total"] == 0
    assert client.get("/api/events", params={"first_only": True}).json()["total"] == 3
    assert client.get("/api/events", params={"event_type": "NEWS"}).status_code == 422


def test_event_detail_marks_overlap_across_events(seeded: dict, client: TestClient):
    detail = client.get(f"/api/events/{seeded['first']}").json()
    assert [a["url"] for a in detail["articles"]] == ["https://x.com/1"]
    assert detail["entities"] == [
        {"id": "NVDA", "name": "NVIDIA", "role": "subject", "direction": None}
    ]
    (impact,) = detail["impacts"]
    assert impact["paths"][0]["relation_type"] == "supplier"
    # 只查這一個事件，也看得出同一天還有第二個事件影響廣達
    assert impact["outcome"]["overlap"] is True
    assert client.get("/api/events/999").status_code == 404


def test_reviews(seeded: dict, client: TestClient, fresh_engine: Engine):
    with Session(fresh_engine) as session:
        impact_id = session.scalar(select(Impact.id).where(Impact.event_id == seeded["third"]))
    url = f"/api/impacts/{impact_id}/reviews"
    created = client.post(url, json={"verdict": "agree", "note": "法說會有提到"})
    assert created.status_code == 201 and created.json()["verdict"] == "agree"
    client.post(url, json={"verdict": "disagree"})
    detail = client.get(f"/api/events/{seeded['third']}").json()
    assert detail["impacts"][0]["review"]["verdict"] == "disagree"  # 最新的一筆
    assert client.post(url, json={"verdict": "maybe"}).status_code == 422
    assert client.post("/api/impacts/999/reviews", json={"verdict": "agree"}).status_code == 404
    with Session(fresh_engine) as session:
        assert len(session.scalars(select(Review)).all()) == 2


def test_stock_page(seeded: dict, client: TestClient):
    assert [a["code"] for a in client.get("/api/assets", params={"q": "廣"}).json()] == ["2382"]
    page = client.get("/api/assets/tw:2382").json()
    assert page["asset"]["name"] == "廣達"
    assert (
        len(page["prices"]) == 180 and page["prices"][-1]["date"] == seeded["days"][-1].isoformat()
    )
    assert [e["event_id"] for e in page["events"]] == [
        seeded["third"],
        seeded["second"],
        seeded["first"],
    ]
    (relation,) = page["relations"]
    assert (relation["from_name"], relation["relation_name"], relation["role"]) == (
        "NVIDIA",
        "供應商",
        "AI 伺服器",
    )
    assert page["exposures"] == []
    # 每個反應日一筆：同一天的兩個事件合併成淨方向，加上另一天的第三個事件
    track = page["track_record"]
    assert track["n"] == 2
    assert track["hit_rate"] in (0, 0.5, 1) and track["baseline_hit_rate"] in (0, 0.5, 1)
    assert client.get("/api/assets/tw:9999").status_code == 404


def test_calendar(seeded: dict, client: TestClient):
    items = client.get("/api/calendar").json()
    assert [i["name"] for i in items] == ["美國 CPI", "NVIDIA 財報"]
    cpi = items[0]
    assert (cpi["consensus"], cpi["previous"], cpi["event_id"]) == (0.3, 0.2, None)
    assert [s["code"] for s in cpi["above"]] == ["2382"] and cpi["below"] == []
    assert len(client.get("/api/calendar", params={"days": 31}).json()) == 3


def test_reflection_and_overnight_summary(seeded: dict, client: TestClient, fresh_engine: Engine):
    assert client.get("/api/overnight").json() == {"taken_at": None, "quotes": []}
    days = seeded["days"]
    # 第三個事件的反應日 days[181]：08:45 的快照算數，09:30 的在開盤後，不算
    before_open = datetime.combine(days[181], datetime.min.time(), TAIPEI) + timedelta(
        hours=8, minutes=45
    )
    after_open = before_open + timedelta(minutes=45)
    with Session(fresh_engine) as session, session.begin():
        session.add_all(
            [
                OvernightSnapshot(
                    taken_at=before_open, asset_id="idx:SOX", last_price=210.0, ref_close=200.0
                ),
                OvernightSnapshot(
                    taken_at=after_open, asset_id="idx:SOX", last_price=150.0, ref_close=200.0
                ),
                OvernightSnapshot(
                    taken_at=after_open, asset_id="idx:NDX", last_price=300.0, ref_close=None
                ),
            ]
        )
    page = client.get("/api/events").json()
    by_id = {e["id"]: e["impacts"][0] for e in page["events"]}
    reflection = by_id[seeded["third"]]["reflection"]
    assert reflection["regressor_id"] == "idx:SOX" and reflection["regressor_name"] == "idx:SOX"
    assert reflection["implied"] == pytest.approx(0.4 * math.log(210 / 200))
    expected = (
        "mostly"
        if reflection["implied"] >= reflection["sigma"]
        else "partial"
        if reflection["implied"] >= 0.1 * reflection["sigma"]
        else "not_yet"
    )
    assert reflection["level"] == expected
    # 前兩個事件的反應日 days[171] 開盤前沒有快照
    assert by_id[seeded["first"]]["reflection"] is None

    # 頁首：最近一批（開盤後那一批），沒有參考價的變動是 None
    summary = client.get("/api/overnight").json()
    assert datetime.fromisoformat(summary["taken_at"]) == after_open
    quotes = {q["asset_id"]: q for q in summary["quotes"]}
    assert quotes["idx:SOX"]["change"] == pytest.approx(-0.25)
    assert quotes["idx:NDX"]["change"] is None
    assert [q["asset_id"] for q in summary["quotes"]] == ["idx:SOX", "idx:NDX"]  # CSV 的順序


def test_unreflected_only_filter(seeded: dict, client: TestClient, fresh_engine: Engine):
    days = seeded["days"]
    taken_at = datetime.combine(days[181], datetime.min.time(), TAIPEI) + timedelta(hours=8)
    with Session(fresh_engine) as session, session.begin():
        # 費半大跌：判斷是上漲，隔夜隱含的方向相反 → 尚未反映
        session.add(
            OvernightSnapshot(
                taken_at=taken_at, asset_id="idx:SOX", last_price=150.0, ref_close=200.0
            )
        )
    now = datetime.combine(days[181], datetime.min.time(), TAIPEI)
    params = {"unreflected_only": True}
    # 事件早於 7 天前：不列入
    assert client.get("/api/events", params=params).json()["total"] == 0
    from finance_monitor.api import queries
    from finance_monitor.api.market import MarketCache

    with Session(fresh_engine) as session:
        page = queries.event_page(session, MarketCache(), unreflected_only=True, now=now)
    assert [e.id for e in page.events] == [seeded["third"]]
    assert page.events[0].impacts[0].reflection.level == "not_yet"
