"""回補新聞 → 事件（Message Batches）：重複報導不送、批次取回、不合規則即時重跑、依時間建事件、
批次沒取回時停下來。用假的 API client 與向量，不連網。"""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from finance_monitor import backfill_events as bf
from finance_monitor.candidates import EntityDictionary, EntityInfo
from finance_monitor.db.models import (
    Article,
    Event,
    EventArticle,
    Extraction,
    LlmBatch,
    PipelineCursor,
)
from finance_monitor.embedding import normalize
from finance_monitor.extraction import Extractor
from finance_monitor.factors import sync_factors
from finance_monitor.graph import read_themes, sync_themes
from finance_monitor.universe import read_companies, sync_companies

pytestmark = pytest.mark.db

DAY = datetime(2024, 7, 1, tzinfo=UTC)
UNTIL = DAY + timedelta(days=2)
ENTITIES = EntityDictionary([EntityInfo("NVDA", "company", "NVIDIA", ("Nvidia",), "NVDA")])


def _vec(*parts: float) -> np.ndarray:
    v = np.zeros(8, dtype=np.float32)
    v[: len(parts)] = parts
    return normalize(v)


VECTORS = {
    "Nvidia beats": _vec(1, 0),
    "Nvidia tops estimates": _vec(1, 0.1),  # 和上一則相似度約 0.995：同一則報導
    "Fed holds rates": _vec(0, 1),
    "Nvidia raises outlook": _vec(
        1, 0.9
    ),  # 和 Nvidia 兩則相似度約 0.74、0.81：不是同一則，新穎度低
    "Bad output": _vec(0, 0, 1),
}


class FakeEmbedder:
    def embed(self, texts: list[str]) -> np.ndarray:
        return np.array([VECTORS[t] for t in texts])


def _answer(title: str) -> dict:
    if title == "Fed holds rates":
        return {"relevant": False}
    return {
        "relevant": True, "event_type": "EARN", "summary_zh": title, "evidence": title,
        "entities": [{"entity_id": "NVDA", "role": "subject"}], "themes": [], "factors": [],
        "surprise": 1, "surprise_basis": "", "is_rumor": False, "unknown_entities": [],
    }  # fmt: skip


def _message(payload: dict) -> SimpleNamespace:
    usage = SimpleNamespace(
        input_tokens=10, output_tokens=5, cache_read_input_tokens=100, cache_creation_input_tokens=0
    )
    content = [SimpleNamespace(type="text", text=json.dumps(payload))]
    return SimpleNamespace(stop_reason="end_turn", content=content, usage=usage, model="m")


def _title_of(user_text: str) -> str:
    return next(t for t in VECTORS if t in user_text)


class FakeClient:
    """Message Batches：create 記下請求，ended 之前 retrieve 回 in_progress。"""

    def __init__(self) -> None:
        self.batches: dict[str, list[dict]] = {}
        self.ended: set[str] = set()
        self.errored: set[str] = set()  # 這些標題的結果是 errored
        self.sync_calls: list[str] = []
        self.messages = SimpleNamespace(
            batches=SimpleNamespace(
                create=self._create, retrieve=self._retrieve, results=self._results
            )
        )
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._sync))

    def _create(self, requests: list[dict]) -> SimpleNamespace:
        batch_id = f"b{len(self.batches) + 1}"
        self.batches[batch_id] = requests
        return SimpleNamespace(id=batch_id)

    def _retrieve(self, batch_id: str) -> SimpleNamespace:
        status = "ended" if batch_id in self.ended else "in_progress"
        return SimpleNamespace(processing_status=status)

    def _results(self, batch_id: str):
        for request in self.batches[batch_id]:
            title = _title_of(request["params"]["messages"][0]["content"])
            if title in self.errored:
                result = SimpleNamespace(type="errored")
            elif title == "Bad output":
                result = SimpleNamespace(
                    type="succeeded", message=_message({**_answer(title), "surprise": 9})
                )
            else:
                result = SimpleNamespace(type="succeeded", message=_message(_answer(title)))
            yield SimpleNamespace(custom_id=request["custom_id"], result=result)

    def _sync(self, **kwargs) -> SimpleNamespace:
        title = _title_of(kwargs["messages"][0]["content"])
        self.sync_calls.append(title)
        return _message(_answer(title))

    def end_all(self) -> None:
        self.ended |= set(self.batches)


@pytest.fixture
def engine(fresh_engine: Engine) -> Engine:
    with Session(fresh_engine) as session, session.begin():
        sync_factors(session)
        sync_companies(session, [c for c in read_companies() if c.id == "NVDA"])
        sync_themes(session, read_themes())
    return fresh_engine


def _add(engine: Engine, title: str, minutes: int) -> int:
    with Session(engine) as session, session.begin():
        article = Article(
            source="gdelt/x.com", url=f"https://x.com/{title}", title=title,
            first_seen_at=DAY + timedelta(minutes=minutes), ingest_mode="backfill",
        )  # fmt: skip
        session.add(article)
        session.flush()
        return article.id


def _run(engine: Engine, client: FakeClient, **kw) -> bf.SubmitSummary:
    extractor = Extractor(client, "claude-haiku-5-5", ENTITIES)
    return bf.submit(engine, extractor, FakeEmbedder(), until=UNTIL, **kw)


def test_backfill_until_stops_at_the_first_gap(tmp_path: Path):
    path = tmp_path / "done.txt"
    assert bf.backfill_until(path) is None
    path.write_text("2024-07-02\n2024-07-01\n2024-07-04\n", encoding="utf-8")
    assert bf.backfill_until(path) == datetime(2024, 7, 3, tzinfo=UTC)
    assert date(2024, 7, 3) == bf.backfill_until(path).date()


def test_full_cycle(engine: Engine):
    beat = _add(engine, "Nvidia beats", 0)
    dup = _add(engine, "Nvidia tops estimates", 5)
    fed = _add(engine, "Fed holds rates", 5)
    later = _add(engine, "Nvidia raises outlook", 60)
    bad = _add(engine, "Bad output", 90)
    client = FakeClient()
    extractor = Extractor(client, "claude-haiku-5-5", ENTITIES)

    summary = bf.submit(engine, extractor, FakeEmbedder(), until=UNTIL)
    assert (summary.articles, summary.duplicates, summary.submitted) == (5, 1, 4)
    (requests,) = client.batches.values()
    assert [bf.article_id_of(r["custom_id"]) for r in requests] == [beat, fed, later, bad]
    params = requests[0]["params"]
    assert "fallbacks" not in params and params["system"][0]["cache_control"]
    # 批次還沒結束：再送一次不會重送，建事件停在第一則
    assert bf.submit(engine, extractor, FakeEmbedder(), until=UNTIL).submitted == 0
    assert bf.collect(engine, extractor).still_running == 1
    assert bf.build(engine, until=UNTIL).blocked_at == DAY

    client.end_all()
    collected = bf.collect(engine, extractor)
    assert collected.statuses == {"ok": 3, "irrelevant": 1}
    assert collected.retried == 1 and client.sync_calls == ["Bad output"]  # 不合規則：即時重跑

    built = bf.build(engine, until=UNTIL)
    assert (built.articles, built.events, built.attached, built.blocked_at) == (5, 3, 1, None)
    with Session(engine) as session:
        extractions = {e.article_id: e for e in session.scalars(select(Extraction))}
        events = {e.first_article_id: e for e in session.scalars(select(Event))}
        assert extractions[dup].event_id == events[beat].id
        assert (
            session.scalar(
                select(func.count())
                .select_from(EventArticle)
                .where(EventArticle.event_id == events[beat].id)
            )
            == 2
        )
        assert extractions[fed].event_id is None
        assert events[beat].novelty == 1.0
        assert events[later].novelty < 1.0  # 和 Nvidia 事件相似
        assert session.get(PipelineCursor, bf.BUILD_CURSOR).article_id == bad
        assert session.scalar(select(LlmBatch)).collected_at is not None
    # 再跑一次什麼都不做
    assert bf.build(engine, until=UNTIL).articles == 0
    assert bf.pending_count(engine, UNTIL) == (0, 0)


def test_failed_requests_are_resubmitted_and_block_building(engine: Engine):
    first = _add(engine, "Nvidia beats", 0)
    _add(engine, "Fed holds rates", 10)
    client = FakeClient()
    client.errored.add("Nvidia beats")
    extractor = Extractor(client, "claude-haiku-5-5", ENTITIES)
    bf.submit(engine, extractor, FakeEmbedder(), until=UNTIL)
    client.end_all()
    assert bf.collect(engine, extractor).failed == 1
    assert bf.build(engine, until=UNTIL).blocked_at == DAY  # 第一則還沒有結果
    assert bf.pending_count(engine, UNTIL) == (1, 0)

    client.errored.clear()
    again = bf.submit(engine, extractor, FakeEmbedder(), until=UNTIL)
    assert again.submitted == 1
    client.end_all()
    bf.collect(engine, extractor)
    assert bf.build(engine, until=UNTIL).events == 1
    with Session(engine) as session:
        assert session.scalar(select(Event.first_article_id)) == first


def test_limits_and_queue_cap(engine: Engine, monkeypatch: pytest.MonkeyPatch):
    for i, title in enumerate(["Nvidia beats", "Fed holds rates", "Bad output"]):
        _add(engine, title, i * 10)
    client = FakeClient()
    assert _run(engine, client, limit=1).submitted == 1
    capped = _run(engine, client, max_queued=2)
    assert capped.submitted == 1 and capped.stopped
    assert sum(len(r) for r in client.batches.values()) == 2
    # 超過 until 的新聞不碰
    _add(engine, "Nvidia raises outlook", 60 * 24 * 3)
    assert bf.pending_count(engine, UNTIL)[0] == 3
