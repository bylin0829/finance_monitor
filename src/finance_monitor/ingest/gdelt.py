"""GDELT 即時新聞：每 15 分鐘一檔的 GKG 2.1 原始檔（spec v0.8 決定，取代 DOC API）。

為什麼不用 DOC API：從本機連線時 HTTPS 握手被重置、HTTP 一直回 429（2026-12 實測），
而原始檔可以正常下載。里程碑 4 回補歷史新聞也用 GKG，即時與回補用同一份資料、同一套篩選。

每個檔案約 900 則（多為英文來源），每則有網址、來源網站與 Extras 裡的 <PAGE_TITLE>；
用 seeds/news_watchlist.csv 比對標題，命中的才寫入 articles。只有標題，沒有全文。

回補（GdeltBackfill，spec v0.17）：一天 96 個檔案（UTC 日），每檔約 6 MB，2 年約 7 萬個檔案、
400 多 GB，下載後只留命中的標題，不存原始檔。幾個執行緒同時下載，寫入由主執行緒以一天為
單位進行；整天都處理完才記入進度檔（data/gdelt_backfill_done.txt），中斷後重跑會跳過已完成
的日子，沒完成的那天整天重抓（網址去重，不會重複寫入）。回補的新聞 ingest_mode = backfill，
first_seen_at 用 GDELT 收錄時間。
"""

import html
import io
import logging
import re
import threading
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from finance_monitor.clock import utc_now
from finance_monitor.config import ROOT
from finance_monitor.db.models import Article
from finance_monitor.db.session import write_session
from finance_monitor.ingest.http import FetchError, NotFoundError, ThrottledClient
from finance_monitor.ingest.news import (
    RawArticle,
    WatchItem,
    matches,
    read_watchlist,
    store_articles,
)

log = logging.getLogger(__name__)

GDELT_BASE = "https://data.gdeltproject.org/gdeltv2"
SLOT = timedelta(minutes=15)
# 第一次執行時往回抓多久；停機超過 MAX_CATCH_UP 的部分不補（那是回補的工作）
FIRST_RUN_LOOKBACK = timedelta(hours=1)
MAX_CATCH_UP = timedelta(hours=6)
SOURCE_PREFIX = "gdelt/"

# GKG 2.1 欄位位置（tab 分隔，共 27 欄）
COL_DATE, COL_COLLECTION, COL_SOURCE, COL_URL, COL_EXTRAS = 1, 2, 3, 4, 26
WEB_COLLECTION = "1"
PAGE_TITLE = re.compile(r"<PAGE_TITLE>(.*?)</PAGE_TITLE>", re.S)


def slot_url(slot: datetime) -> str:
    return f"{GDELT_BASE}/{slot.astimezone(UTC):%Y%m%d%H%M%S}.gkg.csv.zip"


def parse_slot(text: str) -> datetime:
    return datetime.strptime(text, "%Y%m%d%H%M%S").replace(tzinfo=UTC)


def parse_lastupdate(text: str) -> datetime:
    """lastupdate.txt 每行是「大小 md5 網址」，取 GKG 那一行的時間。"""
    for line in text.splitlines():
        if m := re.search(r"/(\d{14})\.gkg\.csv\.zip\s*$", line):
            return parse_slot(m.group(1))
    raise ValueError(f"lastupdate.txt 找不到 GKG 檔：{text[:200]!r}")


def parse_gkg(content: bytes, watchlist: list[WatchItem]) -> list[RawArticle]:
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        text = z.read(z.namelist()[0]).decode("utf-8", errors="replace")
    articles = []
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) <= COL_EXTRAS or cols[COL_COLLECTION] != WEB_COLLECTION:
            continue
        m = PAGE_TITLE.search(cols[COL_EXTRAS])
        if not m:
            continue
        title = html.unescape(m.group(1)).strip()
        if not title or not matches(watchlist, title):
            continue
        articles.append(
            RawArticle(
                source=SOURCE_PREFIX + cols[COL_SOURCE].lower(),
                url=cols[COL_URL],
                title=title,
                published_at=parse_slot(cols[COL_DATE]),
                lang="en",
            )
        )
    return articles


class GdeltSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0, retries=2, backoff=20)

    def latest_slot(self) -> datetime:
        return parse_lastupdate(self.http.get_text(f"{GDELT_BASE}/lastupdate.txt"))

    def slot(self, slot: datetime) -> bytes:
        return self.http.get_bytes(slot_url(slot))


def last_stored_slot(engine: Engine) -> datetime | None:
    with Session(engine) as session:
        return session.scalar(
            select(func.max(Article.published_at)).where(
                Article.source.like(f"{SOURCE_PREFIX}%"), Article.ingest_mode == "live"
            )
        )


class GdeltPoller:
    """記得上次處理到哪個時段；程序重啟時從資料庫裡最新一則 GDELT 新聞的時段接著抓。"""

    def __init__(
        self,
        engine: Engine,
        *,
        source: GdeltSource | None = None,
        watchlist: list[WatchItem] | None = None,
    ) -> None:
        self.engine = engine
        self.source = source or GdeltSource()
        self.watchlist = watchlist if watchlist is not None else read_watchlist()
        self.last_slot: datetime | None = None

    def poll(self) -> int:
        """處理所有還沒處理的時段，回傳新增的新聞數。"""
        latest = self.source.latest_slot()
        if self.last_slot is None:
            self.last_slot = last_stored_slot(self.engine) or latest - FIRST_RUN_LOOKBACK
        start = max(self.last_slot + SLOT, latest - MAX_CATCH_UP)
        if start - SLOT > self.last_slot:
            log.warning("GDELT 停機太久，%s～%s 的時段不補（需要時用回補）", self.last_slot, start)

        added = 0
        slot = start
        while slot <= latest:
            try:
                articles = parse_gkg(self.source.slot(slot), self.watchlist)
            except NotFoundError:
                log.warning("GDELT 缺少 %s 的檔案，略過", slot)
                articles = []
            with write_session(self.engine) as session, session.begin():
                n = store_articles(session, articles, first_seen_at=utc_now())
            log.info("GDELT %s：命中 %d 則，新增 %d 則", slot, len(articles), n)
            added += n
            self.last_slot = slot
            slot += SLOT
        return added


# ---------- 回補 ----------

BACKFILL_STATE = ROOT / "data" / "gdelt_backfill_done.txt"
SLOTS_PER_DAY = 96


def day_slots(day: date) -> list[datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return [start + i * SLOT for i in range(SLOTS_PER_DAY)]


def first_live_day(engine: Engine) -> date | None:
    """最早一則即時 GDELT 新聞的日期（UTC）：回補到這天為止，避免和即時擷取重疊。"""
    with Session(engine) as session:
        first = session.scalar(
            select(func.min(Article.first_seen_at)).where(
                Article.source.like(f"{SOURCE_PREFIX}%"), Article.ingest_mode == "live"
            )
        )
    return first.date() if first else None


@dataclass
class BackfillSummary:
    days: int = 0  # 這次處理完成的日子
    skipped: int = 0  # 之前已完成的日子
    articles: int = 0
    missing: int = 0  # GDELT 沒有的檔案
    failed_days: list[date] = field(default_factory=list)  # 有檔案下載失敗，下次重跑


class GdeltBackfill:
    def __init__(
        self,
        engine: Engine,
        *,
        workers: int = 4,
        source_factory: Callable[[], GdeltSource] = GdeltSource,
        watchlist: list[WatchItem] | None = None,
        state_path: Path = BACKFILL_STATE,
    ) -> None:
        self.engine = engine
        self.workers = workers
        self.source_factory = source_factory
        self.watchlist = watchlist if watchlist is not None else read_watchlist()
        self.state_path = state_path
        self._local = threading.local()

    def done_days(self) -> set[date]:
        if not self.state_path.exists():
            return set()
        lines = self.state_path.read_text(encoding="utf-8").split()
        return {date.fromisoformat(line) for line in lines}

    def _mark_done(self, day: date) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with self.state_path.open("a", encoding="utf-8") as f:
            f.write(day.isoformat() + "\n")

    def _fetch(self, slot: datetime) -> list[RawArticle] | None:
        """命中的新聞；檔案不存在時是空清單，下載失敗時是 None。"""
        source = getattr(self._local, "source", None)
        if source is None:
            source = self._local.source = self.source_factory()
        try:
            return parse_gkg(source.slot(slot), self.watchlist)
        except NotFoundError:
            return []
        except FetchError as exc:
            log.warning("GDELT %s 下載失敗：%s", slot, exc)
            return None

    def run(
        self,
        start: date,
        end: date,
        *,
        progress: Callable[[date, int], None] | None = None,
    ) -> BackfillSummary:
        """回補 [start, end) 的每一天（UTC 日）。"""
        summary = BackfillSummary()
        done = self.done_days()
        days = [start + timedelta(days=i) for i in range((end - start).days)]
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for day in days:
                if day in done:
                    summary.skipped += 1
                    continue
                results = list(pool.map(self._fetch, day_slots(day)))
                articles = [a for r in results if r for a in r]
                summary.missing += sum(r == [] for r in results)
                with write_session(self.engine) as session, session.begin():
                    added = store_articles(
                        session, articles, first_seen_at=None, ingest_mode="backfill"
                    )
                summary.articles += added
                if any(r is None for r in results):
                    summary.failed_days.append(day)
                else:
                    self._mark_done(day)
                    summary.days += 1
                log.info("GDELT 回補 %s：命中 %d 則，新增 %d 則", day, len(articles), added)
                if progress:
                    progress(day, added)
        return summary
