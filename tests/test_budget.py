"""Claude API 月預算：費用計算、本月加總、批次中的預估、回補與即時抽取在預算用完時停下。"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from test_backfill_events import ENTITIES, UNTIL, FakeClient, FakeEmbedder
from test_backfill_events import _add as add_backfill
from test_events import NOW, _add, _ok, _pipeline, _vec

from finance_monitor import backfill_events as bf
from finance_monitor.budget import Budget, batch_request_cost, cost_usd, period, spent
from finance_monitor.db.models import Article, Extraction, LlmBatch
from finance_monitor.extraction import Extractor, Usage
from finance_monitor.universe import read_companies, sync_companies


def test_cost_usd_prices_each_token_kind():
    usage = Usage(input_tokens=1_000_000, cache_read_tokens=1_000_000, output_tokens=1_000_000)
    assert cost_usd(usage, "claude-haiku-5-5") == pytest.approx(0.10 + 0.01 + 0.50)
    assert cost_usd(usage, "claude-haiku-5-5", batch=True) == pytest.approx(0.305)
    # 不認得的模型用最貴的估
    assert cost_usd(usage, "unknown") == pytest.approx(4.00 + 0.20 + 20.00)
    assert 5e-5 < batch_request_cost("claude-haiku-5-5") < 2e-4


def test_period_follows_the_reset_time():
    taipei_morning = datetime(2026, 12, 31, 20, 0, tzinfo=UTC)  # 台北已經是 1/1
    assert period(taipei_morning) == (
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2027, 1, 1, tzinfo=UTC),
    )
    anchor = datetime.fromisoformat("2026-12-13T10:25:00+08:00")
    start, end = period(datetime(2026, 12, 4, 7, 0, tzinfo=UTC), anchor)
    assert start == datetime(2026, 11, 13, 2, 25, tzinfo=UTC)
    assert end == datetime(2026, 12, 13, 2, 25, tzinfo=UTC)
    assert period(end, anchor)[0] == end  # 重置那一刻起算新的一期
    assert period(datetime(2027, 3, 1, tzinfo=UTC), anchor)[0] == datetime(
        2027, 2, 13, 2, 25, tzinfo=UTC
    )
    jan31 = datetime(2027, 1, 31, tzinfo=UTC)  # 沒有 31 日的月份用月底
    assert period(datetime(2027, 3, 1, tzinfo=UTC), jan31)[0] == datetime(2027, 2, 28, tzinfo=UTC)
    with pytest.raises(ValueError):
        period(anchor=datetime(2026, 12, 13, 10, 25))  # noqa: DTZ001


def _extraction(engine: Engine, cost: float, created_at: datetime | None = None) -> None:
    with Session(engine) as session, session.begin():
        article = Article(
            source="gdelt/x.com", url=f"https://x.com/{cost}-{created_at}", title="t",
            first_seen_at=datetime(2024, 1, 1, tzinfo=UTC), ingest_mode="backfill",
        )  # fmt: skip
        session.add(article)
        session.flush()
        row = Extraction(
            article_id=article.id, status="irrelevant", prompt_version="p", input_mode="title",
            cost_usd=cost,
        )  # fmt: skip
        if created_at is not None:
            row.created_at = created_at
        session.add(row)


@pytest.mark.db
def test_spent_counts_this_month_only(fresh_engine: Engine):
    _extraction(fresh_engine, 1.5)
    _extraction(fresh_engine, 2.0)
    _extraction(fresh_engine, 7.0, created_at=datetime(2020, 1, 31, tzinfo=UTC))
    assert spent(fresh_engine, datetime(2026, 1, 1, tzinfo=UTC)) == pytest.approx(3.5)


@pytest.mark.db
def test_in_flight_batches_are_reserved(fresh_engine: Engine):
    with Session(fresh_engine) as session, session.begin():
        session.add(LlmBatch(id="b1", model="m", prompt_version="p", article_ids=[1, 2, 3]))
    status = Budget(10, live_reserve=2).status(fresh_engine, "claude-haiku-5-5")
    assert status.reserved == pytest.approx(3 * batch_request_cost("claude-haiku-5-5"))
    assert status.backfill_remaining == pytest.approx(8 - status.reserved)


@pytest.mark.db
def test_backfill_stops_at_budget(fresh_engine: Engine):
    engine = fresh_engine
    with Session(engine) as session, session.begin():
        sync_companies(session, [c for c in read_companies() if c.id == "NVDA"])
    for i, title in enumerate(["Nvidia beats", "Fed holds rates", "Bad output"]):
        add_backfill(engine, title, i * 10)
    model = "claude-haiku-5-5"
    per = batch_request_cost(model)
    budget = Budget(limit=1 + 2.5 * per, live_reserve=1)  # 回補只夠送 2 則
    assert budget.backfill_requests(engine, model) == 2

    client = FakeClient()
    extractor = Extractor(client, model, ENTITIES)
    allowed = budget.backfill_requests(engine, model)
    assert bf.submit(engine, extractor, FakeEmbedder(), until=UNTIL, limit=allowed).submitted == 2
    # 送出的則數先預留，取回之前不能再送
    assert budget.backfill_requests(engine, model) == 0

    client.end_all()
    bf.collect(engine, extractor)
    with Session(engine) as session:
        costs = list(session.scalars(select(Extraction.cost_usd)))
    assert len(costs) == 2 and all(c > 0 for c in costs)
    assert spent(engine, datetime(2026, 1, 1, tzinfo=UTC)) == pytest.approx(sum(costs))


@pytest.mark.db
def test_live_extraction_stops_when_budget_is_used_up(fresh_engine: Engine):
    _add(fresh_engine, "a", 30)
    pipeline, extractor = _pipeline(fresh_engine, {"a": _vec(1)}, {"a": _ok()})
    extractor.model = "claude-haiku-5-5"
    _extraction(fresh_engine, 5.0)
    summary = pipeline.run(now=NOW, budget=Budget(limit=5.0, live_reserve=0))
    assert summary.processed == 0 and "預算" in summary.error and extractor.seen == []
