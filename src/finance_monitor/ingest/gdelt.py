"""GDELT 即時新聞：每 15 分鐘一檔的 GKG 2.1 原始檔（spec v0.8 決定，取代 DOC API）。

為什麼不用 DOC API：從本機連線時 HTTPS 握手被重置、HTTP 一直回 429（2026-12 實測），
而原始檔可以正常下載。里程碑 4 回補歷史新聞也用 GKG，即時與回補用同一份資料、同一套篩選。

每個檔案約 900 則（多為英文來源），每則有網址、來源網站與 Extras 裡的 <PAGE_TITLE>；
用 seeds/news_watchlist.csv 比對標題，命中的才寫入 articles。只有標題，沒有全文。
"""

import html
import io
import logging
import re
import zipfile
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from finance_monitor.clock import utc_now
from finance_monitor.db.models import Article
from finance_monitor.ingest.http import NotFoundError, ThrottledClient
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
            select(func.max(Article.published_at)).where(Article.source.like(f"{SOURCE_PREFIX}%"))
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
            with Session(self.engine) as session, session.begin():
                n = store_articles(session, articles, first_seen_at=utc_now())
            log.info("GDELT %s：命中 %d 則，新增 %d 則", slot, len(articles), n)
            added += n
            self.last_slot = slot
            slot += SLOT
        return added
