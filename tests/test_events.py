"""新聞 → 事件：聚類（重複報導不呼叫 LLM）、新穎度、可信度與寫入。用假的向量與抽取器。"""

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import (
    Article,
    Event,
    EventArticle,
    EventEntity,
    EventFactor,
    Extraction,
)
from finance_monitor.embedding import normalize
from finance_monitor.events import EventPipeline, credibility, novelty
from finance_monitor.extraction import ArticleInput, ExtractionResult
from finance_monitor.factors import sync_factors
from finance_monitor.graph import read_themes, sync_themes
from finance_monitor.universe import read_companies, sync_companies

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _vec(*parts: float) -> np.ndarray:
    v = np.zeros(8, dtype=np.float32)
    v[: len(parts)] = parts
    return normalize(v)


class FakeEmbedder:
    def __init__(self, vectors: dict[str, np.ndarray]) -> None:
        self.vectors = vectors
        self.calls = 0

    def embed(self, texts: list[str]) -> np.ndarray:
        self.calls += 1
        return np.array([self.vectors[t] for t in texts])


def _ok(**kw) -> dict:
    base = {
        "relevant": True,
        "event_type": "EARN",
        "summary_zh": "摘要",
        "entities": [{"entity_id": "NVDA", "role": "subject"}],
        "themes": [{"theme_id": "ai_server", "direction": 1}],
        "factors": [],
        "surprise": 1.0,
        "surprise_basis": "",
        "is_rumor": False,
        "evidence": "x",
        "unknown_entities": [],
    }
    return {**base, **kw}


class FakeExtractor:
    prompt_version = "p-test"

    def __init__(self, outputs: dict[str, dict | Exception | None]) -> None:
        self.outputs = outputs  # 標題 → 輸出；None 代表無關
        self.seen: list[str] = []

    def extract(self, article: ArticleInput, *, title_only: bool = False) -> ExtractionResult:
        self.seen.append(article.title)
        out = self.outputs[article.title]
        if isinstance(out, Exception):
            raise out
        if out is None:
            return ExtractionResult("irrelevant", "title", {"relevant": False}, model="m")
        return ExtractionResult("ok", "title", out, raw=out, model="m")


@pytest.fixture
def engine(fresh_engine: Engine) -> Engine:
    with Session(fresh_engine) as session, session.begin():
        sync_factors(session)
        sync_companies(session, [c for c in read_companies() if c.id == "NVDA"])
        sync_themes(session, read_themes())
    return fresh_engine


def _add(engine: Engine, title: str, minutes_ago: float, source: str = "gdelt/x.com") -> int:
    with Session(engine) as session, session.begin():
        article = Article(
            source=source,
            url=f"https://{source}/{title}",
            title=title,
            first_seen_at=NOW - timedelta(minutes=minutes_ago),
        )
        session.add(article)
        session.flush()
        return article.id


def _pipeline(engine: Engine, vectors: dict, outputs: dict) -> tuple[EventPipeline, FakeExtractor]:
    extractor = FakeExtractor(outputs)
    return EventPipeline(engine, extractor, FakeEmbedder(vectors)), extractor


def test_novelty_and_credibility_rules():
    assert novelty(None) == 1 and novelty(0.5) == 1 and novelty(0.86) == 0 and novelty(0.95) == 0
    assert novelty(0.82) == pytest.approx(0.5)
    assert credibility("rss/nvda_ir", False) == "A"
    assert credibility("gdelt/reuters.com", False) == "B"
    assert credibility("rss/nvda_ir", True) == "C"


def test_duplicates_join_event_without_calling_llm(engine: Engine):
    a = _add(engine, "Nvidia beats", 30)
    b = _add(engine, "Nvidia tops estimates", 20)
    c = _add(engine, "Fed holds rates", 10)
    vectors = {
        "Nvidia beats": _vec(1, 0),
        "Nvidia tops estimates": _vec(1, 0.1),  # 相似度約 0.995
        "Fed holds rates": _vec(0, 1),
    }
    outputs = {
        "Nvidia beats": _ok(),
        "Fed holds rates": _ok(
            event_type="MACRO",
            entities=[],
            themes=[],
            factors=[{"factor_id": "US_RATE", "direction": 1}],
        ),
    }
    pipeline, extractor = _pipeline(engine, vectors, outputs)
    summary = pipeline.run(now=NOW)
    assert (summary.processed, summary.events, summary.duplicates) == (3, 2, 1)
    assert extractor.seen == ["Nvidia beats", "Fed holds rates"]

    with Session(engine) as session:
        dup = session.scalar(select(Extraction).where(Extraction.article_id == b))
        assert dup.status == "duplicate" and dup.duplicate_of == a and dup.model is None
        nvda_event = session.scalar(select(Event).where(Event.first_article_id == a))
        assert dup.event_id == nvda_event.id
        assert set(
            session.scalars(
                select(EventArticle.article_id).where(EventArticle.event_id == nvda_event.id)
            )
        ) == {a, b}
        assert nvda_event.novelty == 1 and nvda_event.credibility == "B"
        assert nvda_event.surprise_source == "llm"
        roles = {
            (e.entity_id, e.role, e.direction)
            for e in session.scalars(
                select(EventEntity).where(EventEntity.event_id == nvda_event.id)
            )
        }
        assert roles == {("NVDA", "subject", None), ("ai_server", "theme", 1)}
        fed_event = session.scalar(select(Event).where(Event.first_article_id == c))
        [factor] = session.scalars(select(EventFactor).where(EventFactor.event_id == fed_event.id))
        assert (factor.factor_id, factor.direction) == ("US_RATE", 1)
        assert session.scalar(select(Article.embedding).where(Article.id == c)) is not None

    # 第二次執行沒有新東西
    assert pipeline.run(now=NOW).processed == 0


def test_related_story_gets_lower_novelty(engine: Engine):
    _add(engine, "first", 30)
    later = _add(engine, "follow-up", 10)
    # 餘弦相似度 0.82：介於 RELATED_SIM 與 SAME_EVENT_SIM 之間
    angle = np.arccos(0.82)
    vectors = {"first": _vec(1, 0), "follow-up": _vec(np.cos(angle), np.sin(angle))}
    pipeline, _ = _pipeline(engine, vectors, {"first": _ok(), "follow-up": _ok()})
    assert pipeline.run(now=NOW).events == 2
    with Session(engine) as session:
        event = session.scalar(select(Event).where(Event.first_article_id == later))
        assert event.novelty == pytest.approx(0.5, abs=0.01)


def test_irrelevant_duplicates_are_skipped_too(engine: Engine):
    _add(engine, "celebrity", 30)
    _add(engine, "celebrity again", 20)
    vectors = {"celebrity": _vec(1), "celebrity again": _vec(1)}
    pipeline, extractor = _pipeline(engine, vectors, {"celebrity": None})
    summary = pipeline.run(now=NOW)
    assert (summary.irrelevant, summary.duplicates, summary.events) == (1, 1, 0)
    assert extractor.seen == ["celebrity"]
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(EventArticle)) == 0


def test_official_release_does_not_join_a_rumor(engine: Engine):
    _add(engine, "rumor", 30)
    official = _add(engine, "official", 10, source="rss/nvda_ir")
    vectors = {"rumor": _vec(1), "official": _vec(1)}
    outputs = {"rumor": _ok(is_rumor=True), "official": _ok()}
    pipeline, extractor = _pipeline(engine, vectors, outputs)
    summary = pipeline.run(now=NOW)
    assert summary.events == 2 and extractor.seen == ["rumor", "official"]
    with Session(engine) as session:
        event = session.scalar(select(Event).where(Event.first_article_id == official))
        assert event.credibility == "A" and event.novelty == 1


def test_window_ignores_old_and_later_articles(engine: Engine):
    _add(engine, "old", 60 * 80)  # 80 小時前：超過即時處理的範圍，不處理
    _add(engine, "new", 10)
    vectors = {"old": _vec(1), "new": _vec(1)}
    pipeline, extractor = _pipeline(engine, vectors, {"new": _ok()})
    assert pipeline.run(now=NOW).events == 1
    assert extractor.seen == ["new"]


def test_api_error_stops_and_resumes_next_run(engine: Engine):
    _add(engine, "a", 30)
    _add(engine, "b", 20)
    vectors = {"a": _vec(1, 0), "b": _vec(0, 1)}
    pipeline, extractor = _pipeline(engine, vectors, {"a": RuntimeError("overloaded"), "b": _ok()})
    summary = pipeline.run(now=NOW)
    assert summary.processed == 0 and "overloaded" in summary.error
    extractor.outputs["a"] = _ok()
    summary = pipeline.run(now=NOW)
    assert summary.processed == 2 and summary.error is None
    # 向量第一輪就算好、存起來了，第二輪不重算
    assert pipeline.embedder.calls == 1


def _add_backfill(engine: Engine, title: str, at: datetime) -> int:
    with Session(engine) as session, session.begin():
        article = Article(
            source="gdelt/x.com",
            url=f"https://x.com/backfill/{title}",
            title=title,
            first_seen_at=at,
            ingest_mode="backfill",
        )
        session.add(article)
        session.flush()
        return article.id


def test_backfill_processes_old_articles_in_chunks(engine: Engine, monkeypatch):
    monkeypatch.setattr("finance_monitor.events.CHUNK", 2)
    old = datetime(2025, 3, 1, 12, 0, tzinfo=UTC)
    first = _add_backfill(engine, "Nvidia beats", old)
    _add_backfill(engine, "Fed holds rates", old + timedelta(hours=1))
    _add_backfill(engine, "Nvidia tops estimates", old + timedelta(hours=2))  # 下一批
    _add(engine, "live news", 10)
    vectors = {
        "Nvidia beats": _vec(1, 0),
        "Fed holds rates": _vec(0, 1),
        "Nvidia tops estimates": _vec(1, 0.1),
        "live news": _vec(0, 0, 1),
    }
    outputs = {"Nvidia beats": _ok(), "Fed holds rates": None, "live news": _ok()}
    pipeline, extractor = _pipeline(engine, vectors, outputs)
    assert pipeline.pending_count(backfill=True) == 3
    assert pipeline.pending_count(now=NOW) == 1

    seen = []
    summary = pipeline.run(backfill=True, progress=lambda s: seen.append(s.processed))
    assert (summary.processed, summary.events, summary.duplicates) == (3, 1, 1)
    assert seen == [2, 3]  # 兩批
    # 第二批的重複報導比對到第一批已寫入的新聞
    assert extractor.seen == ["Nvidia beats", "Fed holds rates"]
    with Session(engine) as session:
        event = session.scalar(select(Event).where(Event.first_article_id == first))
        assert (
            session.scalar(
                select(func.count())
                .select_from(EventArticle)
                .where(EventArticle.event_id == event.id)
            )
            == 2
        )
    assert pipeline.pending_count(backfill=True) == 0

    # 即時的流程不處理回補的新聞，反之亦然
    assert pipeline.run(now=NOW).processed == 1
    assert pipeline.run(backfill=True, limit=5).processed == 0
