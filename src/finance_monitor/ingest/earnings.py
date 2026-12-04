"""30 家國際大廠的財報日，寫入 calendar_events（kind = earnings，indicator = EARN:<公司代碼>）。

- 歷史與公布當下：SEC EDGAR 的 8-K（Item 2.02「經營成果」），時間用送件接受時間，精確到秒。
  EDGAR 要求 User-Agent 附聯絡信箱（.env 的 CONTACT_EMAIL），沒設定時略過。
  外國私人發行人（ASML、GlobalFoundries）不送 8-K，沒有歷史。
- 未來：Nasdaq 的財報日曆，一天一個請求，往後掃 SCAN_DAYS 天。只有日期與盤前／盤後，
  時間是預估值：盤前美東 08:00，其餘美東 16:30。台股在美股前一天收盤，這個預估差幾小時不影響
  「從哪個台股交易日起算」。8-K 出現後，預估的那一列會被實際時間取代。
- 交車數、初步結果預告等也用 Item 2.02 的申報不算財報日（split_preliminary）。
- 沒有美國掛牌的公司（三星、SK hynix、Maersk、Hapag-Lloyd、Adidas、Airbus）目前沒有來源。
"""

import logging
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import Engine

from finance_monitor.clock import utc_now
from finance_monitor.db.session import write_session
from finance_monitor.ingest.calendar import (
    NEW_YORK,
    SUPERSEDE_WINDOW,
    CalendarSummary,
    Indicator,
    at_new_york,
    sync_indicator,
)
from finance_monitor.ingest.http import FetchError, ThrottledClient
from finance_monitor.ingest.tw_sources import FormatError
from finance_monitor.universe import Company, read_companies

log = logging.getLogger(__name__)

EDGAR_SUBMISSIONS = "https://data.sec.gov/submissions"
NASDAQ_CALENDAR = "https://api.nasdaq.com/api/calendar/earnings"
SCAN_DAYS = 60
# 季度財報間隔約 90 天；30 天內還有下一筆 2.02，前一筆是預告（見 split_preliminary）
PRELIMINARY_WINDOW = timedelta(days=30)
NASDAQ_NO_RECORD = 1002
PRE_MARKET = time(8, 0)
AFTER_HOURS = time(16, 30)


# ---------- SEC EDGAR ----------

_COLUMNS = ("form", "items", "filingDate", "acceptanceDateTime")


def parse_edgar_earnings(block: dict, start: date) -> list[datetime]:
    """從一段申報清單（recent 或較舊的分檔，兩者欄位相同）取出 8-K Item 2.02 的送件時間。"""
    if any(c not in block for c in _COLUMNS):
        raise FormatError(f"EDGAR 申報清單欄位不同：{sorted(block)[:10]}")
    result = []
    for form, items, filed, accepted in zip(
        block["form"], block["items"], block["filingDate"], block["acceptanceDateTime"], strict=True
    ):
        if form != "8-K" or "2.02" not in items.split(",") or date.fromisoformat(filed) < start:
            continue
        result.append(datetime.fromisoformat(accepted).astimezone(UTC))
    return sorted(set(result))


class EdgarSource:
    def __init__(self, contact_email: str, http: ThrottledClient | None = None) -> None:
        # EDGAR 上限每秒 10 個請求
        self.http = http or ThrottledClient(
            0.2, user_agent=f"finance-monitor/0.1 ({contact_email})"
        )

    def earnings_filings(self, cik: str, start: date) -> list[datetime]:
        info = self.http.get_json(f"{EDGAR_SUBMISSIONS}/CIK{cik}.json", {})
        if "filings" not in info or "recent" not in info["filings"]:
            raise FormatError(f"EDGAR submissions 格式不同：CIK{cik}")
        times = parse_edgar_earnings(info["filings"]["recent"], start)
        # 申報很多的公司，recent 只有最近約 1000 筆；較舊的在分檔裡
        for older in info["filings"].get("files", []):
            if date.fromisoformat(older["filingTo"]) >= start:
                block = self.http.get_json(f"{EDGAR_SUBMISSIONS}/{older['name']}", {})
                times += parse_edgar_earnings(block, start)
        return sorted(set(times))


# ---------- Nasdaq 財報日曆 ----------


def parse_nasdaq_rows(payload: dict, day: date) -> dict[str, datetime]:
    """回傳 {代碼: 預估公布時間 UTC}。週末或沒有資料的日子 rows 是空值。"""
    data = payload.get("data")
    codes = [m.get("code") for m in (payload.get("status") or {}).get("bCodeMessage") or []]
    if data is None and NASDAQ_NO_RECORD in codes:
        return {}  # 假日等沒有任何公司公布的日子
    if not isinstance(data, dict) or "rows" not in data:
        raise FormatError(f"Nasdaq 財報日曆格式不同：{str(payload)[:200]}")
    result = {}
    for row in data["rows"] or []:
        local = PRE_MARKET if row.get("time") == "time-pre-market" else AFTER_HOURS
        result[row["symbol"].upper()] = at_new_york(day, local)
    return result


class NasdaqCalendarSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0)

    def upcoming(self, symbols: set[str], first: date, days: int) -> dict[str, list[datetime]]:
        found: dict[str, list[datetime]] = {s: [] for s in symbols}
        for offset in range(days):
            day = first + timedelta(days=offset)
            if day.weekday() >= 5:
                continue
            payload = self.http.get_json(NASDAQ_CALENDAR, {"date": day.isoformat()})
            for symbol, when in parse_nasdaq_rows(payload, day).items():
                if symbol in symbols:
                    found[symbol].append(when)
        return found


# ---------- 同步 ----------


def update_earnings(
    engine: Engine,
    companies: list[Company],
    *,
    start: date,
    edgar: EdgarSource | None,
    nasdaq: NasdaqCalendarSource | None = None,
    now: datetime | None = None,
) -> CalendarSummary:
    now = now or utc_now()
    nasdaq = nasdaq or NasdaqCalendarSource()
    summary = CalendarSummary()

    upcoming: dict[str, list[datetime]] | None = None
    symbols = {c.us_ticker.upper() for c in companies if c.us_ticker}
    try:
        upcoming = nasdaq.upcoming(symbols, now.astimezone(NEW_YORK).date(), SCAN_DAYS)
    except (FetchError, FormatError) as exc:
        log.error("Nasdaq 財報日曆失敗：%s", exc)
        summary.skipped["nasdaq"] = str(exc)
    if edgar is None:
        summary.skipped["edgar"] = "沒有設定 CONTACT_EMAIL"
    # Nasdaq 只涵蓋到掃描範圍的最後一天；更晚的未來排程不因它沒列出而刪除
    confirmed_until = now + timedelta(days=SCAN_DAYS - 1)

    for company in companies:
        code = f"EARN:{company.id}"
        if not company.us_ticker:
            continue
        filings: list[datetime] = []
        if company.cik and edgar is not None:
            try:
                filings = edgar.earnings_filings(company.cik, start)
            except (FetchError, FormatError) as exc:
                log.error("財報日 %s（EDGAR）失敗：%s", company.id, exc)
                summary.skipped[code] = str(exc)
                continue
        elif company.cik:
            continue  # 有 8-K 歷史可取、但沒有聯絡信箱：不動，避免留下重複的預估列
        if upcoming is None:
            if not filings:
                continue
            estimates: list[datetime] = []
            confirmed = now - timedelta(days=1)  # 不刪任何未來排程
        else:
            estimates = [
                t
                for t in upcoming.get(company.us_ticker.upper(), [])
                if all(abs(t - f) > SUPERSEDE_WINDOW for f in filings)
            ]
            confirmed = confirmed_until
        results, preliminary = split_preliminary(filings, estimates)
        indicator = Indicator(
            code, "earnings", f"{company.name} 財報", "earnings", "", None, company.id
        )
        with write_session(engine) as session, session.begin():
            added, removed = sync_indicator(
                session,
                indicator,
                results + estimates,
                now=now,
                confirmed_until=confirmed,
                # 預告本身也放進來：以前寫入過的預告列會因此被刪掉
                superseded_by=results + preliminary,
            )
        summary.added[code], summary.removed[code] = added, removed
        log.info(
            "財報日 %s：%d 筆（略過預告 %d 筆），新增 %d、刪除 %d",
            company.id, len(results) + len(estimates), len(preliminary), added, removed,
        )  # fmt: skip
    return summary


def split_preliminary(
    filings: list[datetime], estimates: list[datetime]
) -> tuple[list[datetime], list[datetime]]:
    """把 8-K 2.02 分成（季度財報、預告）。

    Item 2.02 不只用在季度財報：Tesla 每季初的交車數、各公司財報前的初步結果預告也用它。
    這些不是排定的財報，屬於突發新聞，交給新聞流程。判斷方式：PRELIMINARY_WINDOW 內
    後面還有另一筆 2.02 或 Nasdaq 預估的財報日，前一筆就是預告。
    """
    later = sorted(filings + estimates)
    results, preliminary = [], []
    for f in filings:
        is_prelim = any(f < t <= f + PRELIMINARY_WINDOW for t in later)
        (preliminary if is_prelim else results).append(f)
    return results, preliminary


def daily_update(engine: Engine | None = None) -> CalendarSummary:
    from finance_monitor.config import get_settings
    from finance_monitor.ingest.tw_prices import DEFAULT_HISTORY_START

    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    email = get_settings().contact_email
    return update_earnings(
        engine,
        read_companies(),
        start=DEFAULT_HISTORY_START,
        edgar=EdgarSource(email) if email else None,
    )
