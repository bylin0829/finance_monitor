"""官方 RSS／Atom：國際大廠 IR 新聞稿、央行與政府機關。一手來源，可信度最高。

seeds/news_feeds.csv 列出要輪詢的 feed：
- filter = all：全部寫入（大廠 IR、央行這類每則都相關的來源）。
- filter = watchlist：標題要命中 seeds/news_watchlist.csv 才寫入（發文量大、主題雜的機關）。
- user_agent = contact：該站要求 User-Agent 附聯絡信箱（SEC EDGAR、BLS）。.env 沒有設定
  CONTACT_EMAIL 時略過這些 feed。

下列大廠的 IR 網站從本機連線會被 Akamai 等防護擋下（2026-12 實測），改用 SEC 申報 feed：
Broadcom、Alphabet、Tesla、Applied Materials、ASML、Lululemon、GlobalFoundries。
Maersk、Hapag-Lloyd、Airbus 目前沒有可用的 feed，只靠 GDELT。

第一次看到某個 feed 時，裡面常有幾個月前的舊稿；發布超過 MAX_ITEM_AGE 的不寫入，
避免舊聞以「剛看到」的時間進入事件流。
"""

import csv
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import feedparser
from sqlalchemy import Engine

from finance_monitor.clock import utc_now
from finance_monitor.config import ROOT
from finance_monitor.db.session import write_session
from finance_monitor.ingest.http import FetchError, ThrottledClient
from finance_monitor.ingest.news import (
    RawArticle,
    WatchItem,
    matches,
    read_watchlist,
    store_articles,
)

log = logging.getLogger(__name__)

FEEDS_CSV = ROOT / "seeds" / "news_feeds.csv"
MAX_ITEM_AGE = timedelta(days=7)
SOURCE_PREFIX = "rss/"
FEED_KINDS = ("ir", "central_bank", "government")
FILTERS = ("all", "watchlist")


@dataclass(frozen=True)
class Feed:
    id: str
    kind: str
    entity: str
    url: str
    filter: str
    user_agent: str


def read_feeds(path: Path = FEEDS_CSV) -> list[Feed]:
    with path.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    feeds, seen = [], set()
    for i, r in enumerate(rows, start=2):
        if not r.get("id") or not r.get("url"):
            raise ValueError(f"{path.name} 第 {i} 行缺少 id 或 url")
        if r["id"] in seen:
            raise ValueError(f"{path.name} 第 {i} 行 id 重複：{r['id']}")
        seen.add(r["id"])
        if r["kind"] not in FEED_KINDS:
            raise ValueError(f"{path.name} 第 {i} 行 kind 必須是 {FEED_KINDS}：{r['kind']}")
        if r["filter"] not in FILTERS:
            raise ValueError(f"{path.name} 第 {i} 行 filter 必須是 {FILTERS}：{r['filter']}")
        if r["user_agent"] not in ("default", "contact"):
            raise ValueError(f"{path.name} 第 {i} 行 user_agent 必須是 default 或 contact")
        feeds.append(
            Feed(r["id"], r["kind"], r.get("entity", ""), r["url"], r["filter"], r["user_agent"])
        )
    return feeds


def _entry_time(entry: feedparser.FeedParserDict) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    return datetime(*parsed[:6], tzinfo=UTC) if parsed else None


def parse_feed(
    content: bytes, feed: Feed, watchlist: list[WatchItem], now: datetime
) -> list[RawArticle]:
    parsed = feedparser.parse(content)
    if parsed.bozo and not parsed.entries:
        raise FetchError(f"{feed.id} 不是可解析的 RSS／Atom：{parsed.get('bozo_exception')}")
    lang = (parsed.feed.get("language") or "en").split("-")[0].lower()
    articles = []
    for entry in parsed.entries:
        title, link = entry.get("title", "").strip(), entry.get("link", "").strip()
        if not title or not link:
            continue
        published = _entry_time(entry)
        if published and now - published > MAX_ITEM_AGE:
            continue
        if feed.filter == "watchlist" and not matches(watchlist, title):
            continue
        summary = entry.get("summary") or entry.get("description")
        articles.append(
            RawArticle(SOURCE_PREFIX + feed.id, link, title, published, lang, summary=summary)
        )
    return articles


@dataclass
class FeedSummary:
    added: dict[str, int] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)


class RssPoller:
    def __init__(
        self,
        engine: Engine,
        *,
        feeds: list[Feed] | None = None,
        watchlist: list[WatchItem] | None = None,
        clients: dict[str, ThrottledClient] | None = None,
        contact_email: str | None = None,
    ) -> None:
        self.engine = engine
        self.feeds = feeds if feeds is not None else read_feeds()
        self.watchlist = watchlist if watchlist is not None else read_watchlist()
        # 每個 feed 一次輪詢只發一個請求，失敗就等下一輪，不在這裡久等重試
        if clients is None:
            clients = {"default": ThrottledClient(0.5, retries=1, backoff=5, timeout=30)}
            if contact_email:
                clients["contact"] = ThrottledClient(
                    0.5, retries=1, backoff=5, timeout=30,
                    user_agent=f"finance-monitor/0.1 ({contact_email})",
                )  # fmt: skip
        self.clients = clients
        skipped = sorted({f.id for f in self.feeds if f.user_agent not in clients})
        if skipped:
            log.info(
                "沒有設定 CONTACT_EMAIL，略過 %d 個 feed：%s", len(skipped), ", ".join(skipped)
            )
            self.feeds = [f for f in self.feeds if f.user_agent in clients]

    def poll(self) -> FeedSummary:
        summary = FeedSummary()
        for feed in self.feeds:
            try:
                content = self.clients[feed.user_agent].get_bytes(feed.url)
                articles = parse_feed(content, feed, self.watchlist, utc_now())
            except FetchError as exc:
                log.warning("RSS %s 失敗：%s", feed.id, exc)
                summary.failed[feed.id] = str(exc)
                continue
            with write_session(self.engine) as session, session.begin():
                summary.added[feed.id] = store_articles(session, articles, first_seen_at=utc_now())
        log.info(
            "RSS：%d 個 feed 新增 %d 則，失敗 %d 個",
            len(summary.added),
            sum(summary.added.values()),
            len(summary.failed),
        )
        return summary
