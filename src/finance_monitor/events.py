"""新聞 → 事件（spec「系統架構」第 2 階段：事件抽取與聚類）。

流程（每則還沒處理過的即時新聞，依 first_seen_at 先後）：
1. 標題轉成文字向量（embedding.py）。
2. 和 72 小時內已處理的新聞比相似度（只比 first_seen_at 不晚於自己的，避免前視）。
   相似度 ≥ SAME_EVENT_SIM 視為同一則報導：不呼叫 LLM，沿用先到那則的結果（status = duplicate），
   先到那則有事件時，這則也加入該事件（event_articles）。
3. 其餘的呼叫 LLM 抽取（extraction.py）。相關的新聞建立一個事件；新穎度依它和 72 小時內
   既有事件的最高相似度遞減：低於 RELATED_SIM 為 1（首發），到 SAME_EVENT_SIM 降為 0。
4. 每則新聞都在 extractions 留一筆，代表已處理；LLM 原始輸出也存在那裡備查。

例外：官方來源（rss/）不併入傳聞（可信度 C）的事件。公司或機構正式公告先前的傳聞，是新的資訊。

可信度（spec「三個分數的定義」）：傳聞為 C；官方 RSS 為 A；其餘為 B。
surprise 第一版一律來自 LLM（surprise_source = llm）；有共識預期時改用行事曆計算，留待之後。

相似度門檻是用 2026-12-02 的 293 則新聞目測定的初始值（同一事件的改寫標題約 0.86 以上），
之後依實際聚類結果調整。

API 錯誤（網路、限流、伺服器錯誤）時停下來，還沒處理的新聞留到下一輪；寫入以一則新聞為單位。

回補（backfill=True，里程碑 4）：處理 ingest_mode = backfill、還沒處理的新聞，不限 72 小時，
流程完全相同（first_seen_at 是 GDELT 收錄時間）。依時間先後每 CHUNK 則一批：算向量、載入
前 72 小時的已處理新聞，再逐則處理，所以幾十萬則也不會一次全部載入。
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np
from sqlalchemy import Engine, exists, func, select
from sqlalchemy.orm import Session

from finance_monitor.budget import Budget, cost_usd
from finance_monitor.clock import utc_now
from finance_monitor.db.models import (
    Article,
    Event,
    EventArticle,
    EventEntity,
    EventFactor,
    Extraction,
)
from finance_monitor.db.session import write_session
from finance_monitor.embedding import Embedder, embedding_text, from_bytes, to_bytes
from finance_monitor.extraction import ArticleInput, ExtractionResult, Extractor

log = logging.getLogger(__name__)

SAME_EVENT_SIM = 0.86
RELATED_SIM = 0.78
CLUSTER_WINDOW = timedelta(hours=72)
# 只處理這段時間內首次看到的新聞；更早的屬於回補（里程碑 4），不在即時流程補抽
LIVE_LOOKBACK = timedelta(hours=72)
REUSABLE_STATUSES = ("ok", "irrelevant", "duplicate")
CHUNK = 1000


def credibility(source: str, is_rumor: bool) -> str:
    if is_rumor:
        return "C"
    return "A" if source.startswith("rss/") else "B"


def novelty(max_similarity: float | None) -> float:
    """72 小時內沒有相似事件為 1；相似度從 RELATED_SIM 到 SAME_EVENT_SIM 線性降到 0。"""
    if max_similarity is None or max_similarity < RELATED_SIM:
        return 1.0
    ratio = (SAME_EVENT_SIM - max_similarity) / (SAME_EVENT_SIM - RELATED_SIM)
    return round(min(max(ratio, 0.0), 1.0), 3)


@dataclass
class _PoolEntry:
    article_id: int
    first_seen_at: datetime
    vector: np.ndarray
    event_id: int | None
    credibility: str | None


@dataclass
class ProcessSummary:
    processed: int = 0
    events: int = 0
    duplicates: int = 0
    irrelevant: int = 0
    invalid: int = 0
    refused: int = 0
    error: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    event_ids: list[int] = field(default_factory=list)


class EventPipeline:
    def __init__(self, engine: Engine, extractor: Extractor, embedder: Embedder) -> None:
        self.engine = engine
        self.extractor = extractor
        self.embedder = embedder

    # ---------- 讀取 ----------

    def _pending_query(self, since: datetime | None):
        """還沒處理的新聞：即時的只看 since 之後，回補的（since 為 None）不限時間。"""
        stmt = select(Article).where(
            Article.ingest_mode == ("live" if since is not None else "backfill"),
            ~exists().where(Extraction.article_id == Article.id),
        )
        if since is not None:
            stmt = stmt.where(Article.first_seen_at >= since)
        return stmt

    def _pending(self, session: Session, since: datetime | None, limit: int) -> list[Article]:
        stmt = self._pending_query(since).order_by(Article.first_seen_at, Article.id)
        return list(session.scalars(stmt.limit(limit)))

    def pending_count(self, *, backfill: bool = False, now: datetime | None = None) -> int:
        since = None if backfill else (now or utc_now()) - LIVE_LOOKBACK
        with Session(self.engine) as session:
            return session.scalar(
                select(func.count()).select_from(self._pending_query(since).subquery())
            )

    def _pool(self, session: Session, since: datetime) -> list[_PoolEntry]:
        rows = session.execute(
            select(
                Article.id,
                Article.first_seen_at,
                Article.embedding,
                Extraction.event_id,
                Event.credibility,
            )  # fmt: skip
            .join(Extraction, Extraction.article_id == Article.id)
            .outerjoin(Event, Event.id == Extraction.event_id)
            .where(
                Article.first_seen_at >= since,
                Article.embedding.is_not(None),
                Extraction.status.in_(REUSABLE_STATUSES),
            )
        )
        pool: dict[int, _PoolEntry] = {}
        for article_id, seen, blob, event_id, cred in rows:
            entry = pool.get(article_id)
            if entry is None or (entry.event_id is None and event_id is not None):
                pool[article_id] = _PoolEntry(article_id, seen, from_bytes(blob), event_id, cred)
        return list(pool.values())

    def _ensure_embeddings(self, articles: list[Article]) -> None:
        missing = [a for a in articles if a.embedding is None]
        if not missing:
            return
        vectors = self.embedder.embed([embedding_text(a.title) for a in missing])
        with write_session(self.engine) as session, session.begin():
            for article, vector in zip(missing, vectors, strict=True):
                article.embedding = to_bytes(vector)
                session.execute(
                    Article.__table__.update()
                    .where(Article.id == article.id)
                    .values(embedding=article.embedding)
                )

    # ---------- 主流程 ----------

    def run(
        self,
        *,
        now: datetime | None = None,
        limit: int | None = None,
        backfill: bool = False,
        progress: Callable[[ProcessSummary], None] | None = None,
        budget: Budget | None = None,
    ) -> ProcessSummary:
        """處理還沒處理的新聞（最多 limit 則）。backfill 時處理回補的新聞。
        有 budget 時，本月預算用完就停（每 CHUNK 則檢查一次）。"""
        since = None if backfill else (now or utc_now()) - LIVE_LOOKBACK
        summary = ProcessSummary()
        while summary.error is None and (limit is None or summary.processed < limit):
            if budget is not None and not budget.live_allowed(self.engine, self.extractor.model):
                summary.error = "本月 Claude API 預算已用完，等下個月再處理"
                log.warning(summary.error)
                break
            size = CHUNK if limit is None else min(CHUNK, limit - summary.processed)
            with Session(self.engine, expire_on_commit=False) as session:
                pending = self._pending(session, since, size)
                if not pending:
                    break
                pool = self._pool(session, pending[0].first_seen_at - CLUSTER_WINDOW)
                session.expunge_all()
            self._ensure_embeddings(pending)

            for article in pending:
                try:
                    entry = self._process(article, pool, summary)
                except Exception as exc:  # API 錯誤等：停下來，下一輪再處理
                    summary.error = f"{type(exc).__name__}: {exc}"
                    log.warning("處理新聞 %d 時發生錯誤，本輪停止：%s", article.id, summary.error)
                    break
                summary.processed += 1
                if entry is not None:
                    pool.append(entry)
            if progress:
                progress(summary)
        log.info(
            "事件抽取：處理 %d 則，新事件 %d、重複 %d、無關 %d、不合格式 %d、拒答 %d",
            summary.processed,
            summary.events,
            summary.duplicates,
            summary.irrelevant,
            summary.invalid,
            summary.refused,
        )
        return summary

    def _process(
        self, article: Article, pool: list[_PoolEntry], summary: ProcessSummary
    ) -> _PoolEntry | None:
        vector = from_bytes(article.embedding)
        start = article.first_seen_at - CLUSTER_WINDOW
        window = [p for p in pool if start <= p.first_seen_at <= article.first_seen_at]
        sims = np.array([float(p.vector @ vector) for p in window])
        official = article.source.startswith("rss/")
        mode = "full" if article.summary else "title"
        version = self.extractor.prompt_version

        # 同一則報導：沿用先到那則的結果
        if len(window) and sims.max() >= SAME_EVENT_SIM:
            best = window[int(sims.argmax())]
            if not (official and best.credibility == "C"):
                with write_session(self.engine) as session, session.begin():
                    session.add(
                        Extraction(
                            article_id=article.id, status="duplicate", prompt_version=version,
                            input_mode=mode, duplicate_of=best.article_id,
                            similarity=float(sims.max()), event_id=best.event_id,
                        )
                    )  # fmt: skip
                    if best.event_id is not None:
                        session.add(EventArticle(event_id=best.event_id, article_id=article.id))
                summary.duplicates += 1
                return _PoolEntry(
                    article.id, article.first_seen_at, vector, best.event_id, best.credibility
                )

        result = self.extractor.extract(
            ArticleInput(article.source, article.title, article.summary, article.first_seen_at)
        )
        summary.input_tokens += result.usage.total_input
        summary.output_tokens += result.usage.output_tokens

        # 新穎度：和 72 小時內既有事件的最高相似度（官方來源不和傳聞比）
        event_sims = [
            s
            for s, p in zip(sims, window, strict=True)
            if p.event_id is not None and not (official and p.credibility == "C")
        ]
        max_sim = max(event_sims) if event_sims else None

        with write_session(self.engine) as session, session.begin():
            event_id, cred = None, None
            if result.status == "ok":
                cred = credibility(article.source, result.output["is_rumor"])
                event_id = self._write_event(session, article, result, novelty(max_sim), cred)
            session.add(
                Extraction(
                    article_id=article.id,
                    status=result.status,
                    prompt_version=version,
                    model=result.model,
                    input_mode=result.input_mode,
                    output=result.output if result.output is not None else result.raw,
                    error=result.error,
                    similarity=max_sim,
                    event_id=event_id,
                    input_tokens=result.usage.total_input,
                    output_tokens=result.usage.output_tokens,
                    cost_usd=cost_usd(result.usage, result.model),
                )
            )
        if result.status == "ok":
            summary.events += 1
            summary.event_ids.append(event_id)
        elif result.status == "irrelevant":
            summary.irrelevant += 1
        elif result.status == "invalid":
            summary.invalid += 1
            log.warning("新聞 %d 抽取兩次都不合規則，送人工：%s", article.id, result.error)
        else:
            summary.refused += 1
        if result.status in REUSABLE_STATUSES:
            return _PoolEntry(article.id, article.first_seen_at, vector, event_id, cred)
        return None

    @staticmethod
    def _write_event(
        session: Session, article: Article, result: ExtractionResult, nov: float, cred: str
    ) -> int:
        return write_event(session, article.id, result.output, nov, cred)


def write_event(session: Session, article_id: int, out: dict, nov: float, cred: str) -> int:
    """一則抽取成功（ok）的新聞建立事件，回傳 event id（回補的 backfill_events.py 也用）。"""
    event = Event(
        event_type=out["event_type"],
        summary_zh=out["summary_zh"],
        surprise=out["surprise"],
        surprise_source="llm",
        novelty=nov,
        credibility=cred,
        first_article_id=article_id,
    )
    session.add(event)
    session.flush()
    session.add(EventArticle(event_id=event.id, article_id=article_id))
    for e in out["entities"]:
        session.add(EventEntity(event_id=event.id, entity_id=e["entity_id"], role=e["role"]))
    for t in out["themes"]:
        session.add(
            EventEntity(
                event_id=event.id, entity_id=t["theme_id"], role="theme",
                direction=t["direction"],
            )
        )  # fmt: skip
    for f in out["factors"]:
        session.add(
            EventFactor(event_id=event.id, factor_id=f["factor_id"], direction=f["direction"])
        )
    return event.id
