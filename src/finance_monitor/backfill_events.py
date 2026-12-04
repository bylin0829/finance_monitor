"""回補新聞 → 事件，用 Message Batches 抽取（spec v0.20「歷史新聞」）。

規則和即時流程（events.py）相同，只是拆成三個可以分開重跑的階段：

1. submit：依 first_seen_at 先後，和 72 小時內「排在自己前面」的新聞比相似度。
   ≥ SAME_EVENT_SIM 的是同一則報導，直接寫入 duplicate（event_id 先空著），不呼叫 LLM；
   其餘送成 Message Batches（只有標題；價格是即時呼叫的一半）。
   和即時的差別：即時的比對池不含 invalid、refused 的新聞，這裡在抽取之前就要決定，所以
   比對池是窗口內所有新聞（invalid、refused 不到千分之一，影響可忽略）。回補只有 GDELT，
   沒有官方來源，「官方不併入傳聞」的例外用不到。
2. collect：取回已結束的批次，檢查規則後寫入 extractions（event_id 先空著）。第一次的輸出
   不合規則時即時重跑一次，和即時流程一樣最多兩次。errored、expired、canceled 的不寫入，
   下次 submit 重送。
3. build：依時間先後建事件，進度記在 pipeline_cursors。新穎度和即時一樣，用和 72 小時內
   既有事件的最高相似度；重複的新聞加入它所沿用那則新聞的事件。碰到還沒有抽取結果的新聞
   （批次還沒取回）就停，下次接著做，所以新穎度不會漏算。

只處理新聞回補已經完成的日子（data/gdelt_backfill_done.txt 從最早一天起連續的部分），
回補還在進行的那一天不碰。
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import numpy as np
from sqlalchemy import Engine, func, select, tuple_, update
from sqlalchemy.orm import Session

from finance_monitor.budget import cost_usd
from finance_monitor.db.models import Article, EventArticle, Extraction, LlmBatch, PipelineCursor
from finance_monitor.db.session import write_session
from finance_monitor.embedding import Embedder, embedding_text, from_bytes, to_bytes
from finance_monitor.events import CLUSTER_WINDOW, SAME_EVENT_SIM, credibility, novelty, write_event
from finance_monitor.extraction import ArticleInput, Extractor
from finance_monitor.ingest.gdelt import BACKFILL_STATE

log = logging.getLogger(__name__)

CHUNK = 1000
BATCH_MAX_REQUESTS = 10_000
# API 上限 256 MB。每則都帶完整的系統提示，SDK 送出時中文會轉成 \uXXXX，一則約 60 KB；
# 一批太大上傳容易逾時，所以取小一點
BATCH_MAX_BYTES = 50_000_000
UPLOAD_TIMEOUT = 1800.0  # 秒
MAX_QUEUED = 100_000  # 還沒取回的批次裡最多幾則（API 對排隊中的請求數有上限）
BUILD_CURSOR = "backfill_events"
WINDOW_SECONDS = CLUSTER_WINDOW.total_seconds()


def backfill_until(state_path: Path = BACKFILL_STATE) -> datetime | None:
    """新聞回補從最早一天起連續完成到哪一天，回傳那天結束的時間（UTC，不含）。"""
    if not state_path.exists():
        return None
    days = sorted({date.fromisoformat(x) for x in state_path.read_text(encoding="utf-8").split()})
    if not days:
        return None
    last = days[0]
    for day in days[1:]:
        if day != last + timedelta(days=1):
            break
        last = day
    return datetime.combine(last + timedelta(days=1), time(), tzinfo=UTC)


def custom_id(article_id: int) -> str:
    return f"a{article_id}"


def article_id_of(custom: str) -> int:
    return int(custom.removeprefix("a"))


def _input(source: str, title: str, seen: datetime) -> ArticleInput:
    return ArticleInput(source, title, None, seen)


def _in_flight(session: Session) -> set[int]:
    ids: set[int] = set()
    for article_ids in session.scalars(
        select(LlmBatch.article_ids).where(LlmBatch.collected_at.is_(None))
    ):
        ids.update(article_ids)
    return ids


def _pending_query(until: datetime):
    return select(Article.id, Article.source, Article.title, Article.first_seen_at).where(
        Article.ingest_mode == "backfill",
        Article.first_seen_at < until,
        ~select(Extraction.id).where(Extraction.article_id == Article.id).exists(),
    )


def pending_count(engine: Engine, until: datetime) -> tuple[int, int]:
    """(還沒有抽取結果的回補新聞, 其中已經在批次裡的)。"""
    with Session(engine) as session:
        total = session.scalar(select(func.count()).select_from(_pending_query(until).subquery()))
        in_flight = len(_in_flight(session))
    return total, in_flight


# ---------- 1. 同一則報導 + 送出批次 ----------


@dataclass
class SubmitSummary:
    articles: int = 0  # 這次看過的新聞
    duplicates: int = 0
    submitted: int = 0  # 送進批次的則數
    batch_ids: list[str] = field(default_factory=list)
    stopped: str | None = None  # 提早停下的原因


def _ensure_embeddings(engine: Engine, embedder: Embedder, rows: list[tuple]) -> dict[int, bytes]:
    """rows 是 (id, title, embedding)。缺向量的算好寫回，回傳 id → 向量位元組。"""
    result = {r[0]: r[2] for r in rows if r[2] is not None}
    missing = [r for r in rows if r[2] is None]
    if missing:
        vectors = embedder.embed([embedding_text(r[1]) for r in missing])
        values = [
            {"id": r[0], "embedding": to_bytes(v)} for r, v in zip(missing, vectors, strict=True)
        ]
        with write_session(engine) as session, session.begin():
            session.execute(update(Article), values)
        result.update({v["id"]: v["embedding"] for v in values})
    return result


class _BatchBuffer:
    def __init__(self, engine: Engine, extractor: Extractor, queued: int, max_queued: int):
        self.engine, self.extractor = engine, extractor
        self.queued, self.max_queued = queued, max_queued
        self.requests: list[dict] = []
        self.article_ids: list[int] = []
        self.size = 0
        self.sent = 0  # 這次送出的則數
        self.batch_ids: list[str] = []
        self._base_size: int | None = None

    @property
    def full(self) -> bool:
        return self.queued + len(self.requests) >= self.max_queued

    def taken(self) -> int:
        """這次送出加上還在緩衝區的則數。"""
        return self.sent + len(self.requests)

    def add(self, article_id: int, source: str, title: str, seen: datetime) -> None:
        prepared = self.extractor.prepare(_input(source, title, seen), title_only=True)
        params = self.extractor.request_params(prepared.user_text)
        if self._base_size is None:  # 系統提示與 schema 每則都一樣，只算一次
            empty = {**params, "messages": [{"role": "user", "content": ""}]}
            self._base_size = len(json.dumps({"custom_id": "a0", "params": empty}))
        size = self._base_size + len(json.dumps(prepared.user_text)) + 16
        if self.requests and (
            len(self.requests) >= BATCH_MAX_REQUESTS or self.size + size > BATCH_MAX_BYTES
        ):
            self.flush()
        self.requests.append({"custom_id": custom_id(article_id), "params": params})
        self.article_ids.append(article_id)
        self.size += size

    def flush(self) -> str | None:
        if not self.requests:
            return None
        client = self.extractor.client
        if hasattr(client, "with_options"):
            client = client.with_options(timeout=UPLOAD_TIMEOUT)
        batch = client.messages.batches.create(requests=self.requests)
        with write_session(self.engine) as session, session.begin():
            session.add(
                LlmBatch(
                    id=batch.id,
                    model=self.extractor.model,
                    prompt_version=self.extractor.prompt_version,
                    article_ids=self.article_ids,
                )
            )
        log.info("送出 Message Batch %s：%d 則", batch.id, len(self.requests))
        self.queued += len(self.requests)
        self.sent += len(self.requests)
        self.batch_ids.append(batch.id)
        self.requests, self.article_ids, self.size = [], [], 0
        return batch.id


def submit(
    engine: Engine,
    extractor: Extractor,
    embedder: Embedder,
    *,
    until: datetime,
    limit: int | None = None,
    max_queued: int = MAX_QUEUED,
    progress: Callable[[SubmitSummary], None] | None = None,
) -> SubmitSummary:
    """依時間先後標出重複報導，其餘送成批次。limit 是這次最多送幾則；排隊中的則數達到
    max_queued 就停（下次再送）。"""
    summary = SubmitSummary()
    with Session(engine) as session:
        in_flight = _in_flight(session)
    buffer = _BatchBuffer(engine, extractor, len(in_flight), max_queued)
    cursor: tuple[datetime, int] | None = None
    version = extractor.prompt_version

    def at_limit() -> bool:
        return limit is not None and buffer.taken() >= limit

    while True:
        if buffer.full:
            summary.stopped = "排隊中的請求已達上限，等批次取回後再送"
            break
        if at_limit():
            break
        stmt = _pending_query(until).order_by(Article.first_seen_at, Article.id)
        if cursor is not None:
            stmt = stmt.where(tuple_(Article.first_seen_at, Article.id) > cursor)
        with Session(engine) as session:
            chunk = [r for r in session.execute(stmt.limit(CHUNK)).all()]
        if not chunk:
            break
        cursor = (chunk[-1][3], chunk[-1][0])
        todo = [r for r in chunk if r[0] not in in_flight]
        if not todo:
            continue
        first, last = todo[0][3], todo[-1][3]
        with Session(engine) as session:
            window = session.execute(
                select(Article.id, Article.title, Article.embedding, Article.first_seen_at)
                .where(
                    Article.first_seen_at >= first - CLUSTER_WINDOW,
                    Article.first_seen_at <= last,
                )
                .order_by(Article.first_seen_at, Article.id)
            ).all()
        vectors = _ensure_embeddings(engine, embedder, [(r[0], r[1], r[2]) for r in window])
        ids = [r[0] for r in window]
        position = {a: i for i, a in enumerate(ids)}
        times = np.array([r[3].timestamp() for r in window])
        matrix = np.array([from_bytes(vectors[a]) for a in ids], dtype=np.float32)

        rows = []
        for article_id, source, title, seen in todo:
            i = position[article_id]
            # 只比排在自己前面（時間先後、同時間比 id）而且在 72 小時內的
            earlier = np.flatnonzero(times[:i] >= times[i] - WINDOW_SECONDS)
            summary.articles += 1
            if len(earlier):
                sims = matrix[earlier] @ matrix[i]
                k = int(sims.argmax())
                if sims[k] >= SAME_EVENT_SIM:
                    rows.append(
                        {
                            "article_id": article_id, "status": "duplicate",
                            "prompt_version": version, "input_mode": "title",
                            "duplicate_of": ids[earlier[k]], "similarity": float(sims[k]),
                        }
                    )  # fmt: skip
                    continue
            if buffer.full or at_limit():
                continue  # 留到下次（重複的照樣先記下）
            buffer.add(article_id, source, title, seen)
            in_flight.add(article_id)
        if rows:
            with write_session(engine) as session, session.begin():
                session.execute(Extraction.__table__.insert(), rows)
            summary.duplicates += len(rows)
        if len(buffer.requests) >= BATCH_MAX_REQUESTS or buffer.full:
            buffer.flush()
        summary.submitted, summary.batch_ids = buffer.sent, buffer.batch_ids
        if progress:
            progress(summary)
    buffer.flush()
    summary.submitted, summary.batch_ids = buffer.sent, buffer.batch_ids
    return summary


# ---------- 2. 取回批次 ----------


@dataclass
class CollectSummary:
    batches: int = 0
    still_running: int = 0
    statuses: dict[str, int] = field(default_factory=dict)
    failed: int = 0  # errored、expired、canceled：下次重送
    retried: int = 0  # 第一次不合規則、即時重跑的
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


def collect(engine: Engine, extractor: Extractor) -> CollectSummary:
    """取回已結束的批次，寫入 extractions。還在跑的批次留到下次。"""
    summary = CollectSummary()
    batches = extractor.client.messages.batches
    with Session(engine) as session:
        open_batches = list(
            session.scalars(select(LlmBatch).where(LlmBatch.collected_at.is_(None)))
        )
        session.expunge_all()
    for record in open_batches:
        if batches.retrieve(record.id).processing_status != "ended":
            summary.still_running += 1
            continue
        wanted = set(record.article_ids)
        with Session(engine) as session:
            articles = {
                r[0]: r
                for r in session.execute(
                    select(Article.id, Article.source, Article.title, Article.first_seen_at).where(
                        Article.id.in_(wanted)
                    )
                )
            }
            done = set(
                session.scalars(
                    select(Extraction.article_id).where(Extraction.article_id.in_(wanted))
                )
            )
        rows, ok, failed = [], 0, 0

        def write(rows: list[dict]) -> None:
            if rows:
                with write_session(engine) as session, session.begin():
                    session.execute(Extraction.__table__.insert(), rows)

        for item in batches.results(record.id):
            article_id = article_id_of(item.custom_id)
            if article_id in done or article_id not in articles:
                continue
            if item.result.type != "succeeded":
                failed += 1
                continue
            _, source, title, seen = articles[article_id]
            prepared = extractor.prepare(_input(source, title, seen), title_only=True)
            result = extractor.complete(prepared, first=item.result.message)
            summary.retried += result.attempts > 1
            summary.statuses[result.status] = summary.statuses.get(result.status, 0) + 1
            summary.input_tokens += result.usage.total_input
            summary.output_tokens += result.usage.output_tokens
            # 重跑是即時呼叫：有重跑的整則用即時價格算（偏高，寧可提早停）
            cost = cost_usd(result.usage, result.model, batch=result.attempts == 1)
            summary.cost_usd += cost
            ok += 1
            rows.append(
                {
                    "article_id": article_id,
                    "status": result.status,
                    "prompt_version": record.prompt_version,
                    "model": result.model,
                    "input_mode": result.input_mode,
                    "output": result.output if result.output is not None else result.raw,
                    "error": result.error,
                    "input_tokens": result.usage.total_input,
                    "output_tokens": result.usage.output_tokens,
                    "cost_usd": cost,
                }
            )
            if len(rows) >= CHUNK:
                write(rows)
                rows = []
        write(rows)
        with write_session(engine) as session, session.begin():
            session.execute(
                update(LlmBatch)
                .where(LlmBatch.id == record.id)
                .values(collected_at=datetime.now(UTC), succeeded=ok, failed=failed)
            )
        summary.batches += 1
        summary.failed += failed
        log.info("取回 Message Batch %s：成功 %d、失敗 %d", record.id, ok, failed)
    return summary


# ---------- 3. 建事件 ----------


@dataclass
class BuildSummary:
    articles: int = 0
    events: int = 0
    attached: int = 0  # 重複的新聞加入既有事件
    blocked_at: datetime | None = None  # 還沒有抽取結果的第一則新聞的時間


def build(engine: Engine, *, until: datetime) -> BuildSummary:
    """依時間先後替回補新聞建事件，碰到還沒有抽取結果的新聞就停。"""
    summary = BuildSummary()
    with Session(engine) as session:
        cursor = session.get(PipelineCursor, BUILD_CURSOR)
        position = (cursor.first_seen_at, cursor.article_id) if cursor else None
    pool_times: list[float] = []
    pool_vectors: list[np.ndarray] = []
    event_of: dict[int, int | None] = {}
    loaded_pool = False

    while True:
        stmt = (
            select(
                Article.id,
                Article.source,
                Article.first_seen_at,
                Article.embedding,
                Extraction.id,
                Extraction.status,
                Extraction.output,
                Extraction.duplicate_of,
                Extraction.event_id,
            )  # fmt: skip
            .outerjoin(Extraction, Extraction.article_id == Article.id)
            .where(Article.ingest_mode == "backfill", Article.first_seen_at < until)
            .order_by(Article.first_seen_at, Article.id)
        )
        if position is not None:
            stmt = stmt.where(tuple_(Article.first_seen_at, Article.id) > position)
        with Session(engine) as session:
            chunk = session.execute(stmt.limit(CHUNK)).all()
            if not chunk:
                break
            start = chunk[0][2]
            if not loaded_pool:
                # 72 小時內已經有事件的新聞（新穎度用）
                for a_id, seen, blob, event_id in session.execute(
                    select(
                        Article.id, Article.first_seen_at, Article.embedding, Extraction.event_id
                    )
                    .join(Extraction, Extraction.article_id == Article.id)
                    .where(
                        Article.first_seen_at >= start - CLUSTER_WINDOW,
                        Article.first_seen_at <= start,
                        Extraction.event_id.is_not(None),
                        Article.embedding.is_not(None),
                    )
                    .order_by(Article.first_seen_at, Article.id)
                ):
                    if position is None or (seen, a_id) <= position:
                        pool_times.append(seen.timestamp())
                        pool_vectors.append(from_bytes(blob))
                        event_of[a_id] = event_id
                loaded_pool = True
            # 重複新聞沿用的那則可能在更早的批次：先查好它的事件
            sources = {r[7] for r in chunk if r[5] == "duplicate"} - set(event_of)
            if sources:
                event_of.update(
                    session.execute(
                        select(Extraction.article_id, Extraction.event_id).where(
                            Extraction.article_id.in_(sources)
                        )
                    ).all()
                )

        done_until = None
        with write_session(engine) as session, session.begin():
            for article_id, source, seen, blob, ext_id, status, output, dup_of, event_id in chunk:
                if status is None:
                    summary.blocked_at = seen
                    break
                vector = from_bytes(blob) if blob is not None else None
                if event_id is not None:  # 已經建好（即時流程處理過的試跑）
                    pass
                elif status == "duplicate":
                    event_id = event_of.get(dup_of)
                    if event_id is not None:
                        session.execute(
                            update(Extraction)
                            .where(Extraction.id == ext_id)
                            .values(event_id=event_id)
                        )
                        session.add(EventArticle(event_id=event_id, article_id=article_id))
                        summary.attached += 1
                elif status == "ok":
                    max_sim = None
                    if pool_vectors and vector is not None:
                        recent = np.array(pool_times) >= seen.timestamp() - WINDOW_SECONDS
                        if recent.any():
                            max_sim = float((np.array(pool_vectors)[recent] @ vector).max())
                    cred = credibility(source, output["is_rumor"])
                    event_id = write_event(session, article_id, output, novelty(max_sim), cred)
                    session.execute(
                        update(Extraction)
                        .where(Extraction.id == ext_id)
                        .values(event_id=event_id, similarity=max_sim)
                    )
                    summary.events += 1
                event_of[article_id] = event_id
                if event_id is not None and vector is not None:
                    pool_times.append(seen.timestamp())
                    pool_vectors.append(vector)
                summary.articles += 1
                done_until = (seen, article_id)
            if done_until is not None:
                row = session.get(PipelineCursor, BUILD_CURSOR)
                if row is None:
                    session.add(
                        PipelineCursor(
                            name=BUILD_CURSOR, first_seen_at=done_until[0], article_id=done_until[1]
                        )
                    )
                else:
                    row.first_seen_at, row.article_id = done_until
                    row.updated_at = datetime.now(UTC)
        if done_until is not None:
            position = done_until
        # 只留 72 小時窗內的池子
        if pool_times:
            keep = np.array(pool_times) >= pool_times[-1] - WINDOW_SECONDS
            if not keep.all():
                idx = np.flatnonzero(keep)
                pool_times = [pool_times[i] for i in idx]
                pool_vectors = [pool_vectors[i] for i in idx]
        if summary.blocked_at is not None:
            break
    log.info(
        "回補事件：%d 則，新事件 %d、加入既有事件 %d%s",
        summary.articles,
        summary.events,
        summary.attached,
        f"；停在 {summary.blocked_at}（批次還沒取回）" if summary.blocked_at else "",
    )
    return summary


def unbuilt_ok(engine: Engine) -> int:
    """抽取成功、還沒建事件的回補新聞數。"""
    with Session(engine) as session:
        return session.scalar(
            select(func.count())
            .select_from(Extraction)
            .join(Article, Article.id == Extraction.article_id)
            .where(
                Article.ingest_mode == "backfill",
                Extraction.status == "ok",
                Extraction.event_id.is_(None),
            )
        )


__all__ = [
    "BuildSummary",
    "CollectSummary",
    "SubmitSummary",
    "backfill_until",
    "build",
    "collect",
    "pending_count",
    "submit",
    "unbuilt_ok",
]
