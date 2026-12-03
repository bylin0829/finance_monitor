"""新聞擷取的共用部分：關鍵字名單、網址正規化、去重與寫入 articles。

去重分兩層：
1. 網址：去掉追蹤參數與 # 之後的部分再比對（articles.url 唯一）。
2. body_hash：第一版不抓全文，用「正規化後的標題」算雜湊。同一篇通訊社稿常被多個網站轉載，
   標題相同、網址不同；DEDUP_WINDOW 內已有相同 body_hash 的就不再寫入。

時間：first_seen_at 一律是系統實際看到的時間（UTC），判斷與回測只能用這個時間點以前的資料；
published_at 是來源給的時間（GDELT 收錄時間、RSS 的 pubDate），只供參考。
例外是回補的新聞（ingest_mode = backfill）：系統當時還沒在跑，first_seen_at 用 GDELT 收錄時間
（spec「歷史新聞」）。
"""

import csv
import hashlib
import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.config import ROOT
from finance_monitor.db.models import Article

log = logging.getLogger(__name__)

WATCHLIST_CSV = ROOT / "seeds" / "news_watchlist.csv"
DEDUP_WINDOW = timedelta(days=7)
# 追蹤用的查詢參數，比對網址時去掉
TRACKING_PARAMS = re.compile(
    r"^(utm_\w+|fbclid|gclid|mc_cid|mc_eid|cmpid|ref|src|ncid|taid)$", re.I
)
# 標題尾端的站名，例：「... | COW97」「... - Reuters」
TITLE_SITE_SUFFIX = re.compile(r"\s+[|\-–—]\s+[^|\-–—]{1,40}$")


@dataclass(frozen=True)
class RawArticle:
    source: str  # 例：gdelt/reuters.com、rss/fed_press
    url: str
    title: str
    published_at: datetime | None
    lang: str | None
    summary: str | None = None  # RSS 的摘要（純文字）；GDELT 沒有


# ---------- 網址與標題 ----------


def canonical_url(url: str) -> str:
    parts = urlsplit(url.strip())
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not TRACKING_PARAMS.match(k)])
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


def clean_title(title: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(title)).strip()


def strip_site_suffix(title: str) -> str:
    """去掉標題尾端的站名（例：「... | The Arkansas Democrat-Gazette」），保留大小寫。"""
    t = clean_title(title)
    while (shorter := TITLE_SITE_SUFFIX.sub("", t)) != t and len(shorter) >= 20:
        t = shorter
    return t


SUMMARY_MAX_CHARS = 4000  # 央行新聞稿的決議常在 2000 字之後
HTML_TAG = re.compile(r"<[^>]+>")


def clean_summary(summary: str | None) -> str | None:
    """RSS 摘要常是 HTML：去掉標籤、還原實體、合併空白，過長的截斷。"""
    if not summary:
        return None
    text = re.sub(r"\s+", " ", html.unescape(HTML_TAG.sub(" ", summary))).strip()
    if len(text) > SUMMARY_MAX_CHARS:
        text = text[:SUMMARY_MAX_CHARS].rsplit(" ", 1)[0] + " …"
    return text or None


def normalize_title(title: str) -> str:
    """去掉站名後綴、標點與大小寫差異，用來判斷是不是同一篇稿。"""
    t = re.sub(r"[^\w\s]", " ", strip_site_suffix(title).lower())
    return re.sub(r"\s+", " ", t).strip()


def body_hash(title: str) -> str:
    return hashlib.sha256(normalize_title(title).encode("utf-8")).hexdigest()


# ---------- 關鍵字名單 ----------


@dataclass(frozen=True)
class WatchItem:
    id: str
    kind: str
    pattern: re.Pattern[str]
    exclude: re.Pattern[str] | None


def compile_terms(terms: str) -> re.Pattern[str] | None:
    """以 | 分隔的詞，比對整個詞。開頭加 = 的詞區分大小寫（例：=Meta 不會比對到 meta-analysis）。"""
    parts = []
    for raw in (t.strip() for t in terms.split("|")):
        case_sensitive = raw.startswith("=")
        term = raw.removeprefix("=")
        if not term:
            continue
        # 頭尾是字母數字時才要求詞邊界（「OPEC+」的 + 後面不能要求 \b）
        regex = (r"\b" if re.match(r"\w", term) else "") + re.escape(term)
        regex += r"\b" if re.search(r"\w$", term) else ""
        parts.append(f"(?-i:{regex})" if case_sensitive else regex)
    return re.compile("|".join(parts), re.I) if parts else None


def read_watchlist(path: Path = WATCHLIST_CSV) -> list[WatchItem]:
    with path.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    items, seen = [], set()
    for i, row in enumerate(rows, start=2):
        if not row.get("id") or not row.get("terms"):
            raise ValueError(f"{path.name} 第 {i} 行缺少 id 或 terms")
        if row["id"] in seen:
            raise ValueError(f"{path.name} 第 {i} 行 id 重複：{row['id']}")
        seen.add(row["id"])
        pattern = compile_terms(row["terms"])
        if pattern is None:
            raise ValueError(f"{path.name} 第 {i} 行 terms 是空的")
        items.append(
            WatchItem(row["id"], row["kind"], pattern, compile_terms(row.get("exclude") or ""))
        )
    return items


def matches(watchlist: list[WatchItem], title: str) -> list[str]:
    """標題命中的名單項目 id。"""
    hits = []
    for item in watchlist:
        if item.pattern.search(title) and not (item.exclude and item.exclude.search(title)):
            hits.append(item.id)
    return hits


# ---------- 寫入 ----------


def store_articles(
    session: Session,
    articles: list[RawArticle],
    *,
    first_seen_at: datetime | None,
    ingest_mode: str = "live",
) -> int:
    """去重後寫入，回傳新增筆數。同一批裡重複的也只留第一則（依時間先後）。

    first_seen_at 為 None 時（回補）每則用自己的 published_at，沒有 published_at 的不寫入。
    標題去重只比 DEDUP_WINDOW 內「更早」的新聞，回補時不會被之後的即時新聞擋掉。
    """
    candidates: dict[str, tuple[RawArticle, str, datetime]] = {}
    for a in articles:
        title = clean_title(a.title)
        seen_at = first_seen_at or a.published_at
        if not title or seen_at is None:
            continue
        url = canonical_url(a.url)
        if url not in candidates:
            candidates[url] = (a, body_hash(title), seen_at)
    if not candidates:
        return 0

    times = [t for _, _, t in candidates.values()]
    earlier: dict[str, list[datetime]] = {}
    for h, seen in session.execute(
        select(Article.body_hash, Article.first_seen_at).where(
            Article.body_hash.in_({h for _, h, _ in candidates.values()}),
            Article.first_seen_at >= min(times) - DEDUP_WINDOW,
            Article.first_seen_at <= max(times),
        )
    ):
        earlier.setdefault(h, []).append(seen)
    known_urls = set(session.scalars(select(Article.url).where(Article.url.in_(candidates))))

    rows = []
    for url, (a, h, seen_at) in sorted(candidates.items(), key=lambda kv: kv[1][2]):
        if url in known_urls or any(
            seen_at - DEDUP_WINDOW <= t <= seen_at for t in earlier.get(h, [])
        ):
            continue
        earlier.setdefault(h, []).append(seen_at)
        rows.append(
            {
                "source": a.source,
                "url": url,
                "title": clean_title(a.title),
                "published_at": a.published_at,
                "first_seen_at": seen_at,
                "lang": a.lang,
                "body_hash": h,
                "ingest_mode": ingest_mode,
                "summary": clean_summary(a.summary),
            }
        )
    if rows:
        session.execute(insert(Article).on_conflict_do_nothing(index_elements=["url"]), rows)
    return len(rows)
