"""新聞擷取：關鍵字比對、去重、GDELT 原始檔解析與輪詢、RSS 解析。不連網。"""

import io
import zipfile
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import Article
from finance_monitor.ingest.gdelt import (
    SLOT,
    GdeltBackfill,
    GdeltPoller,
    day_slots,
    parse_gkg,
    parse_lastupdate,
    slot_url,
)
from finance_monitor.ingest.http import FetchError, NotFoundError
from finance_monitor.ingest.news import (
    SUMMARY_MAX_CHARS,
    RawArticle,
    WatchItem,
    body_hash,
    canonical_url,
    clean_summary,
    compile_terms,
    matches,
    normalize_title,
    read_watchlist,
    store_articles,
    strip_site_suffix,
)
from finance_monitor.ingest.rss import Feed, parse_feed, read_feeds

NOW = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)


def _watch(id_: str, terms: str, exclude: str = "") -> WatchItem:
    return WatchItem(id_, "company", compile_terms(terms), compile_terms(exclude))


WATCH = [
    _watch("NVDA", "Nvidia"),
    _watch("META", "=Meta|Meta's"),
    _watch("AAPL", "=Apple", "Apple Music"),
    _watch("OIL", "=OPEC|OPEC+"),
]


# ---------- 比對與正規化 ----------


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Nvidia beats estimates", ["NVDA"]),
        ("NVIDIA's guidance", ["NVDA"]),
        ("meta-analysis of diets", []),
        ("Meta's capex jumps", ["META"]),
        ("Apple shares fall", ["AAPL"]),
        ("Apple Music year in review", []),
        ("OPEC+ agrees output cut", ["OIL"]),
        ("Nvidianomics", []),
    ],
)
def test_matches(title: str, expected: list[str]):
    assert matches(WATCH, title) == expected


def test_checked_in_watchlist_is_valid():
    ids = {w.id for w in read_watchlist()}
    assert {"NVDA", "TW_TSMC", "FED", "OIL"} <= ids


def test_canonical_url_drops_tracking_and_fragment():
    assert (
        canonical_url("HTTPS://WWW.Reuters.com/markets/x/?utm_source=tw&id=3#top")
        == "https://www.reuters.com/markets/x?id=3"
    )


def test_normalize_title_ignores_site_suffix_and_punctuation():
    a = normalize_title("Nvidia beats estimates, shares rise | COW97")
    b = normalize_title("Nvidia Beats Estimates; Shares Rise - Reuters")
    assert a == b == "nvidia beats estimates shares rise"
    # 太短時不去掉後綴，避免把標題本身切掉
    assert normalize_title("Fed - Powell") == "fed powell"


# ---------- 去重與寫入 ----------


def _raw(url: str, title: str, source: str = "gdelt/x.com") -> RawArticle:
    return RawArticle(source, url, title, NOW, "en")


@pytest.mark.db
def test_store_articles_dedupes_by_url_and_title(fresh_engine: Engine):
    batch = [
        _raw("https://a.com/1?utm_source=x", "Nvidia beats estimates"),
        _raw("https://a.com/1", "Nvidia beats estimates (copy)"),  # 同網址
        _raw("https://b.com/2", "Nvidia Beats Estimates | B News"),  # 轉載
        _raw("https://c.com/3", "Meta's capex jumps"),
    ]
    with Session(fresh_engine) as session, session.begin():
        assert store_articles(session, batch, first_seen_at=NOW) == 2
    with Session(fresh_engine) as session, session.begin():
        later = [_raw("https://d.com/4", "Nvidia beats estimates")]
        assert store_articles(session, later, first_seen_at=NOW + timedelta(days=1)) == 0
        # 超過去重時間窗，同標題算新的一則
        assert store_articles(session, later, first_seen_at=NOW + timedelta(days=8)) == 1

    with Session(fresh_engine) as session:
        first = session.scalar(select(Article).where(Article.url == "https://a.com/1"))
        assert first.first_seen_at == NOW
        assert first.body_hash == body_hash("Nvidia beats estimates")
        assert first.ingest_mode == "live"


# ---------- GDELT ----------


def _gkg_line(date: str, url: str, title: str | None, collection: str = "1") -> str:
    cols = [""] * 27
    cols[0], cols[1], cols[2], cols[3], cols[4] = "id", date, collection, "Example.com", url
    cols[26] = f"<PAGE_TITLE>{title}</PAGE_TITLE>" if title is not None else ""
    return "\t".join(cols)


def _gkg_zip(*lines: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("x.gkg.csv", "\n".join(lines))
    return buf.getvalue()


def test_parse_gkg_keeps_matching_web_articles():
    content = _gkg_zip(
        _gkg_line("20261202083000", "https://a.com/1", "Nvidia &amp; TSMC sign deal"),
        _gkg_line("20261202083000", "https://a.com/2", "Local sports results"),
        _gkg_line("20261202083000", "https://a.com/3", None),
        _gkg_line("20261202083000", "https://a.com/4", "Nvidia print edition", collection="2"),
    )
    [a] = parse_gkg(content, WATCH)
    assert (a.source, a.url, a.title) == (
        "gdelt/example.com",
        "https://a.com/1",
        "Nvidia & TSMC sign deal",
    )
    assert a.published_at == datetime(2026, 12, 2, 8, 30, tzinfo=UTC)


def test_parse_lastupdate_and_slot_url():
    text = (
        "56832 8f3c http://data.gdeltproject.org/gdeltv2/20261202083000.export.CSV.zip\n"
        "3662290 a535 http://data.gdeltproject.org/gdeltv2/20261202083000.gkg.csv.zip\n"
    )
    slot = parse_lastupdate(text)
    assert slot == datetime(2026, 12, 2, 8, 30, tzinfo=UTC)
    assert slot_url(slot).endswith("/20261202083000.gkg.csv.zip")


class FakeGdelt:
    def __init__(self, latest: datetime, missing: set[datetime] = frozenset()):
        self.latest, self.missing = latest, missing
        self.fetched: list[datetime] = []

    def latest_slot(self) -> datetime:
        return self.latest

    def slot(self, slot: datetime) -> bytes:
        self.fetched.append(slot)
        if slot in self.missing:
            raise NotFoundError("404")
        stamp = slot.strftime("%Y%m%d%H%M%S")
        return _gkg_zip(_gkg_line(stamp, f"https://a.com/{stamp}", f"Nvidia update {stamp}"))


@pytest.mark.db
def test_gdelt_poller_catches_up_and_resumes(fresh_engine: Engine):
    latest = datetime(2026, 12, 2, 8, 30, tzinfo=UTC)
    source = FakeGdelt(latest, missing={latest - SLOT})
    poller = GdeltPoller(fresh_engine, source=source, watchlist=WATCH)
    # 第一次：往回 1 小時（4 個時段），缺檔的時段略過
    assert poller.poll() == 3
    assert source.fetched == [latest - 3 * SLOT, latest - 2 * SLOT, latest - SLOT, latest]

    # 沒有新檔時不重抓
    source.fetched.clear()
    assert poller.poll() == 0 and source.fetched == []

    # 程序重啟：從資料庫最新的時段接著抓
    source.latest = latest + 2 * SLOT
    restarted = GdeltPoller(fresh_engine, source=source, watchlist=WATCH)
    assert restarted.poll() == 2
    assert source.fetched == [latest + SLOT, latest + 2 * SLOT]
    with Session(fresh_engine) as session:
        assert session.scalar(select(func.count()).select_from(Article)) == 5


# ---------- RSS ----------

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>IR</title><language>en-us</language>
<item><title>NVIDIA Announces Results</title><link>https://ir.example.com/1</link>
<description>&lt;p&gt;Revenue &lt;b&gt;$57B&lt;/b&gt;&amp;nbsp;up 62%&lt;/p&gt;</description>
<pubDate>Tue, 01 Dec 2026 21:20:00 GMT</pubDate></item>
<item><title>Old news</title><link>https://ir.example.com/0</link>
<pubDate>Mon, 02 Nov 2026 21:20:00 GMT</pubDate></item>
<item><title>No date</title><link>https://ir.example.com/2</link></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Agency</title>
<entry><title>Statement on OPEC+ talks</title><link href="https://gov.example/a"/>
<updated>2026-12-02T01:00:00Z</updated></entry>
<entry><title>Office holiday hours</title><link href="https://gov.example/b"/>
<updated>2026-12-02T02:00:00Z</updated></entry>
</feed>"""


def test_parse_rss_skips_items_older_than_a_week():
    feed = Feed("nvda_ir", "ir", "NVDA", "https://ir.example.com/rss", "all", "default")
    articles = parse_feed(RSS, feed, WATCH, NOW)
    assert [a.url for a in articles] == ["https://ir.example.com/1", "https://ir.example.com/2"]
    assert articles[0].published_at == datetime(2026, 12, 1, 21, 20, tzinfo=UTC)
    assert articles[0].source == "rss/nvda_ir" and articles[0].lang == "en"
    assert articles[1].published_at is None
    assert clean_summary(articles[0].summary) == "Revenue $57B up 62%"
    assert articles[1].summary is None


def test_clean_summary_truncates_long_text():
    assert clean_summary(None) is None and clean_summary("<p> </p>") is None
    text = clean_summary("word " * 1000)
    assert len(text) <= SUMMARY_MAX_CHARS + 2 and text.endswith(" …")


def test_store_articles_keeps_summary(fresh_engine: Engine):
    article = RawArticle("rss/x", "https://x.example/1", "Title", None, "en", "<b>Body</b> text")
    with Session(fresh_engine) as session, session.begin():
        store_articles(session, [article], first_seen_at=NOW)
    with Session(fresh_engine) as session:
        assert session.scalar(select(Article.summary)) == "Body text"


def test_strip_site_suffix_keeps_case():
    assert strip_site_suffix("Nvidia chips found at firms | Northwest Arkansas News") == (
        "Nvidia chips found at firms"
    )


def test_parse_atom_with_watchlist_filter():
    feed = Feed("gov", "government", "", "https://gov.example/feed", "watchlist", "default")
    [a] = parse_feed(ATOM, feed, WATCH, NOW)
    assert (a.title, a.url) == ("Statement on OPEC+ talks", "https://gov.example/a")


def test_checked_in_feeds_are_valid():
    feeds = read_feeds()
    assert feeds and len({f.id for f in feeds}) == len(feeds)


def test_client_keeps_query_string_and_does_not_retry_404():
    import httpx

    from finance_monitor.ingest.http import ThrottledClient

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/missing":
            return httpx.Response(404)
        return httpx.Response(200, content=b"ok")

    client = ThrottledClient(
        0, retries=2, backoff=0, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    url = "https://www.federalregister.gov/api/v1/documents.rss?conditions%5Bagencies%5D%5B%5D=bis"
    assert client.get_bytes(url) == b"ok"
    assert seen == [url]
    with pytest.raises(NotFoundError):
        client.get_bytes("https://x.org/missing")
    assert len(seen) == 2  # 404 不重試


@pytest.mark.db
def test_rss_poller_skips_contact_feeds_without_email(fresh_engine: Engine):
    from finance_monitor.ingest.rss import RssPoller

    feeds = [
        Feed("ir", "ir", "NVDA", "https://ir.example.com/rss", "all", "default"),
        Feed("sec", "ir", "AVGO", "https://sec.example/feed", "all", "contact"),
    ]

    class FakeClient:
        def get_bytes(self, url: str) -> bytes:
            return RSS

    poller = RssPoller(
        fresh_engine, feeds=feeds, watchlist=WATCH, clients={"default": FakeClient()}
    )
    assert [f.id for f in poller.feeds] == ["ir"]
    summary = poller.poll()
    # 測試的 RSS 有一則超過 7 天，所以只寫入 2 則；日期依實際時間判斷，這裡只檢查有寫入
    assert summary.added["ir"] >= 1 and not summary.failed


# ---------- 回補 ----------


def test_store_articles_backfill_uses_published_time(fresh_engine: Engine):
    t0 = datetime(2025, 3, 1, 12, 0, tzinfo=UTC)
    with Session(fresh_engine) as session, session.begin():
        # 之後才有的即時新聞（同標題）不會擋掉更早的回補新聞
        store_articles(session, [_raw("https://live.com/1", "Nvidia beats")], first_seen_at=NOW)
        batch = [
            RawArticle("gdelt/b.com", "https://b.com/2", "Nvidia beats", t0 + SLOT, "en"),
            RawArticle("gdelt/a.com", "https://a.com/1", "Nvidia beats", t0, "en"),  # 較早
            RawArticle("gdelt/c.com", "https://c.com/3", "No time", None, "en"),
        ]
        assert store_articles(session, batch, first_seen_at=None, ingest_mode="backfill") == 1
    with Session(fresh_engine) as session:
        row = session.scalar(select(Article).where(Article.ingest_mode == "backfill"))
        assert (row.url, row.first_seen_at) == ("https://a.com/1", t0)


class FakeArchive:
    """GDELT 歷史檔：每個時段一則；missing 回 404，broken 下載失敗。"""

    def __init__(self, missing=frozenset(), broken=frozenset()):
        self.missing, self.broken = set(missing), set(broken)
        self.fetched: list[datetime] = []

    def slot(self, slot: datetime) -> bytes:
        self.fetched.append(slot)
        if slot in self.missing:
            raise NotFoundError("404")
        if slot in self.broken:
            raise FetchError("timeout")
        stamp = slot.strftime("%Y%m%d%H%M%S")
        return _gkg_zip(_gkg_line(stamp, f"https://a.com/{stamp}", f"Nvidia update {stamp}"))


@pytest.mark.db
def test_gdelt_backfill_resumes_by_day(fresh_engine: Engine, tmp_path):
    d1, d2 = date(2025, 3, 1), date(2025, 3, 2)
    broken = datetime(2025, 3, 2, 5, 0, tzinfo=UTC)
    archive = FakeArchive(missing={datetime(2025, 3, 1, tzinfo=UTC)}, broken={broken})
    state = tmp_path / "done.txt"
    backfill = GdeltBackfill(
        fresh_engine, workers=3, source_factory=lambda: archive, watchlist=WATCH, state_path=state
    )
    summary = backfill.run(d1, d2 + timedelta(days=1))
    assert (summary.days, summary.articles, summary.missing) == (1, 95 + 95, 1)
    assert summary.failed_days == [d2]
    assert backfill.done_days() == {d1}
    assert len(day_slots(d1)) == 96

    # 重跑：跳過完成的那天，失敗的那天整天重抓，已寫入的不重複
    archive.broken.clear()
    archive.fetched.clear()
    again = backfill.run(d1, d2 + timedelta(days=1))
    assert (again.skipped, again.days, again.articles) == (1, 1, 1)
    assert min(archive.fetched) >= datetime(2025, 3, 2, tzinfo=UTC)
    assert backfill.done_days() == {d1, d2}
    with Session(fresh_engine) as session:
        rows = session.execute(select(Article.ingest_mode, Article.first_seen_at)).all()
    assert len(rows) == 191 and {m for m, _ in rows} == {"backfill"}
    assert min(t for _, t in rows) == datetime(2025, 3, 1, 0, 15, tzinfo=UTC)
