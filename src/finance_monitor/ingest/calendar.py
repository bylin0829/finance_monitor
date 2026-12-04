"""經濟行事曆的官方發布排程，寫入 calendar_events（只有排程時間；共識預期與實際值之後再填）。

第一版涵蓋美國總經與 FOMC（spec v0.9）：
- CPI、非農就業：FRED 的發布日曆（API 需要金鑰，.env 的 FRED_API_KEY）。只有日期，
  時間依 BLS 慣例是美東 08:30。BLS 自己的排程要求 User-Agent 附聯絡信箱，所以不直接抓。
- GDP、PCE（個人所得與支出）：BEA 的 iCalendar，含精確時間。
- ISM 製造業指數：每月第一個美國營業日美東 10:00（依規則推算，ISM 網站擋自動程式）。
- FOMC：聯準會的會議日曆網頁，聲明在會議最後一天美東 14:00 公布。
中國的 PMI、CPI、出口之後再做；大廠財報日在 earnings.py。

同步規則：來源裡有、資料庫沒有的新增；未來的排程若來源已經沒有（改期），而且還沒有
實際值、也沒有事件引用，就刪除（連同它的劇本）。過去的排程一律保留。
"""

import html
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, delete, exists, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.clock import utc_now
from finance_monitor.db.models import CalendarEvent, CalendarScenario, Event
from finance_monitor.db.session import write_session
from finance_monitor.ingest.http import FetchError, ThrottledClient
from finance_monitor.ingest.tw_sources import FormatError

log = logging.getLogger(__name__)

NEW_YORK = ZoneInfo("America/New_York")
FRED_API = "https://api.stlouisfed.org/fred"
BEA_ICS = "https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics"
FOMC_CALENDAR = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
# 往後推算規則型排程（ISM）的範圍
RULE_HORIZON = timedelta(days=400)
SUPERSEDE_WINDOW = timedelta(days=3)


@dataclass(frozen=True)
class Indicator:
    code: str
    kind: str  # data / central_bank
    name: str
    source: str  # fred / bea / ism_rule / fomc
    ref: str = ""  # fred：release_id 與預期名稱；bea：比對 SUMMARY 的正規表示式
    local_time: time | None = None  # 來源只有日期時，用這個美東時間
    entity_id: str | None = None  # 財報日：公司實體
    # 劇本用（scenarios.py）：「高於預期」時各因子的方向，最多 2 個（spec「因子層」）。
    # 方向是起草的初始假設，回測後再調整
    factors: tuple[tuple[str, int], ...] = ()


GDP_RELEASE = r"^(GDP|Gross Domestic Product)\b(?!\s+(by|for)\b)"  # 排除各州、郡、波多黎各
PCE_RELEASE = r"^Personal Income and Outlays\b"

# 通膨與升息高於預期：利率上升、風險偏好下降；就業與景氣高於預期：利率上升，非農另看美元、
# GDP 與 ISM 另看風險偏好上升
INFLATION = (("US_RATE", 1), ("RISK", -1))

INDICATORS: tuple[Indicator, ...] = (
    Indicator("US_CPI", "data", "美國 CPI", "fred", "10:Consumer Price Index", time(8, 30),
              factors=INFLATION),
    Indicator("US_NFP", "data", "美國非農就業", "fred", "50:Employment Situation", time(8, 30),
              factors=(("US_RATE", 1), ("USD", 1))),
    Indicator("US_GDP", "data", "美國 GDP", "bea", GDP_RELEASE,
              factors=(("US_RATE", 1), ("RISK", 1))),
    Indicator("US_PCE", "data", "美國 PCE（個人所得與支出）", "bea", PCE_RELEASE,
              factors=INFLATION),
    Indicator("US_ISM_MFG", "data", "美國 ISM 製造業指數", "ism_rule", "", time(10, 0),
              factors=(("US_RATE", 1), ("RISK", 1))),
    Indicator("FOMC", "central_bank", "FOMC 利率決策", "fomc", "", time(14, 0),
              factors=INFLATION),
)  # fmt: skip


def at_new_york(day: date, local: time) -> datetime:
    return datetime.combine(day, local, tzinfo=NEW_YORK).astimezone(UTC)


# ---------- FRED ----------


def parse_fred_release_dates(payload: dict, start: date) -> list[date]:
    if "release_dates" not in payload:
        raise FormatError(f"FRED 發布日曆格式不同：{str(payload)[:200]}")
    days = {date.fromisoformat(r["date"]) for r in payload["release_dates"]}
    return sorted(d for d in days if d >= start)


class FredCalendarSource:
    def __init__(self, api_key: str, http: ThrottledClient | None = None) -> None:
        self.api_key = api_key
        # FRED 對自訂 User-Agent 的 Python 請求不回應，用 httpx 預設值
        self.http = http or ThrottledClient(1.0, user_agent=None)

    def release_dates(self, ref: str, start: date) -> list[date]:
        release_id, expected_name = ref.split(":", 1)
        common = {"api_key": self.api_key, "file_type": "json", "release_id": release_id}
        info = self.http.get_json(f"{FRED_API}/release", common)
        name = (info.get("releases") or [{}])[0].get("name", "")
        if name != expected_name:
            raise FormatError(f"FRED release {release_id} 是「{name}」，預期「{expected_name}」")
        payload = self.http.get_json(
            f"{FRED_API}/release/dates",
            {
                **common,
                "realtime_start": start.isoformat(),
                "realtime_end": "9999-12-31",
                "include_release_dates_with_no_data": "true",
                "sort_order": "asc",
                "limit": "10000",
            },
        )
        return parse_fred_release_dates(payload, start)


# ---------- BEA iCalendar ----------


def parse_ics_events(text: str) -> list[tuple[str, datetime]]:
    """回傳 (SUMMARY, 開始時間 UTC)。處理折行與跳脫字元；只接受帶 Z 的 UTC 時間。"""
    unfolded = re.sub(r"\r?\n[ \t]", "", text)
    events = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", unfolded, re.S):
        summary = re.search(r"^SUMMARY[^:\n]*:(.*)$", block, re.M)
        start = re.search(r"^DTSTART[^:\n]*:(\d{8}T\d{6})Z\s*$", block, re.M)
        if not summary or not start:
            continue
        text_ = re.sub(r"\\([,;\\])", r"\1", summary.group(1)).replace("\\n", " ").strip()
        when = datetime.strptime(start.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
        events.append((text_, when))
    return events


class BeaCalendarSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0)
        self._events: list[tuple[str, datetime]] | None = None

    def matching(self, pattern: str) -> list[datetime]:
        if self._events is None:
            self._events = parse_ics_events(self.http.get_text(BEA_ICS))
            if not self._events:
                raise FormatError("BEA 行事曆沒有任何事件")
        regex = re.compile(pattern)
        return sorted({when for summary, when in self._events if regex.search(summary)})


# ---------- FOMC ----------

MONTHS = {
    m: i
    for i, names in enumerate(
        [
            ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
            ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
            ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
            ("dec", "december"),
        ],
        start=1,
    )
    for m in names
}  # fmt: skip


def parse_fomc_calendar(page: str) -> list[date]:
    """每年一個區塊（「2026 FOMC Meetings」），每列有月份（可能跨月，例：Apr/May）與日期
    （例：27-28、17-18*、30-1）。回傳會議最後一天；臨時會議與書面表決不算。"""
    meetings = []
    panels = re.split(r">(\d{4}) FOMC Meetings<", page)
    for year_text, body in zip(panels[1::2], panels[2::2], strict=True):
        year = int(year_text)
        rows = re.findall(
            r"fomc-meeting__month[^>]*>(.*?)</div>\s*<div[^>]*fomc-meeting__date[^>]*>(.*?)</div>",
            body,
            re.S,
        )
        for month_html, date_html in rows:
            month_text = html.unescape(re.sub(r"<[^>]+>", "", month_html)).strip().lower()
            date_text = html.unescape(re.sub(r"<[^>]+>", "", date_html)).strip().lower()
            if "unscheduled" in date_text or "notation" in date_text:
                continue
            months = [MONTHS[m] for m in re.findall(r"[a-z]+", month_text) if m in MONTHS]
            days = re.findall(r"\d+", date_text)
            if not months or not days:
                raise FormatError(f"FOMC 日曆無法解析：{year} {month_text!r} {date_text!r}")
            meetings.append(date(year, months[-1], int(days[-1])))
    if not meetings:
        raise FormatError("FOMC 日曆找不到任何會議")
    return sorted(meetings)


class FomcCalendarSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0)

    def meetings(self) -> list[date]:
        return parse_fomc_calendar(self.http.get_text(FOMC_CALENDAR))


# ---------- ISM（規則推算） ----------


def us_market_holidays_affecting_first_business_day(year: int) -> set[date]:
    """會落在「每月第一個營業日」範圍內的美國假日：元旦（週日時隔天補假）與勞動節。"""
    labor_day = next(date(year, 9, d) for d in range(1, 8) if date(year, 9, d).weekday() == 0)
    holidays = {date(year, 1, 1), labor_day}
    if date(year, 1, 1).weekday() == 6:
        holidays.add(date(year, 1, 2))
    return holidays


def first_business_days(start: date, end: date) -> list[date]:
    result = []
    month = start.replace(day=1)
    while month <= end:
        holidays = us_market_holidays_affecting_first_business_day(month.year)
        day = month
        while day.weekday() >= 5 or day in holidays:
            day += timedelta(days=1)
        if start <= day <= end:
            result.append(day)
        month = (month + timedelta(days=32)).replace(day=1)
    return result


# ---------- 同步 ----------


@dataclass
class CalendarSummary:
    added: dict[str, int] = field(default_factory=dict)
    removed: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)


def sync_indicator(
    session: Session,
    indicator: Indicator,
    scheduled: list[datetime],
    *,
    now: datetime,
    confirmed_until: datetime | None = None,
    superseded_by: Sequence[datetime] = (),
) -> tuple[int, int]:
    """寫入排程並刪掉已改期的未來排程，回傳（新增、刪除）筆數。

    confirmed_until：來源只涵蓋到這個時間，更晚的未來排程不因來源沒列出而刪除。
    superseded_by：已確定的實際時間（例：財報 8-K 的送件時間）；前後 3 天內、
    沒有實際值的其他排程視為被取代（預估日期變成實際時間），過去的也刪除。
    """
    existing = {
        row.scheduled_at: row
        for row in session.scalars(
            select(CalendarEvent).where(CalendarEvent.indicator == indicator.code)
        )
    }
    desired = set(scheduled)
    new = [t for t in desired if t not in existing]
    if new:
        session.execute(
            insert(CalendarEvent).on_conflict_do_nothing(),
            [
                {
                    "scheduled_at": t,
                    "kind": indicator.kind,
                    "indicator": indicator.code,
                    "entity_id": indicator.entity_id,
                }
                for t in new
            ],
        )

    def is_stale(t: datetime) -> bool:
        if t in desired:
            return False
        if any(abs(t - s) <= SUPERSEDE_WINDOW for s in superseded_by):
            return True
        return t > now and (confirmed_until is None or t <= confirmed_until)

    stale = [
        row.id
        for t, row in existing.items()
        if is_stale(t) and row.actual is None and row.released_at is None
    ]
    removed = 0
    if stale:
        # 劇本是公布前算好的結果，排程改期時跟著刪；被事件引用的排程保留
        referenced = exists().where(Event.calendar_event_id == CalendarEvent.id)
        removable = select(CalendarEvent.id).where(CalendarEvent.id.in_(stale), ~referenced)
        session.execute(
            delete(CalendarScenario).where(CalendarScenario.calendar_event_id.in_(removable))
        )
        result = session.execute(delete(CalendarEvent).where(CalendarEvent.id.in_(removable)))
        removed = result.rowcount or 0
    return len(new), removed


def update_calendar(
    engine: Engine,
    *,
    start: date,
    fred: FredCalendarSource | None,
    bea: BeaCalendarSource | None = None,
    fomc: FomcCalendarSource | None = None,
    now: datetime | None = None,
) -> CalendarSummary:
    now = now or utc_now()
    bea = bea or BeaCalendarSource()
    fomc = fomc or FomcCalendarSource()
    window_start = datetime.combine(start, time(0), tzinfo=UTC)

    def scheduled_for(ind: Indicator) -> list[datetime]:
        if ind.source == "fred":
            if fred is None:
                raise _Skip("沒有設定 FRED_API_KEY")
            return [at_new_york(d, ind.local_time) for d in fred.release_dates(ind.ref, start)]
        if ind.source == "bea":
            return bea.matching(ind.ref)
        if ind.source == "ism_rule":
            end = (now + RULE_HORIZON).date()
            return [at_new_york(d, ind.local_time) for d in first_business_days(start, end)]
        if ind.source == "fomc":
            return [at_new_york(d, ind.local_time) for d in fomc.meetings()]
        raise ValueError(f"未知的來源：{ind.source}")

    summary = CalendarSummary()
    for ind in INDICATORS:
        try:
            scheduled = [t for t in scheduled_for(ind) if t >= window_start]
        except _Skip as exc:
            log.warning("行事曆 %s 略過：%s", ind.code, exc)
            summary.skipped[ind.code] = str(exc)
            continue
        except (FetchError, FormatError) as exc:
            log.error("行事曆 %s 失敗：%s", ind.code, exc)
            summary.skipped[ind.code] = str(exc)
            continue
        with write_session(engine) as session, session.begin():
            added, removed = sync_indicator(session, ind, scheduled, now=now)
        summary.added[ind.code], summary.removed[ind.code] = added, removed
        log.info("行事曆 %s：%d 筆排程，新增 %d、刪除 %d", ind.code, len(scheduled), added, removed)
    return summary


class _Skip(Exception):
    pass


def daily_update(engine: Engine | None = None) -> CalendarSummary:
    from finance_monitor.config import get_settings
    from finance_monitor.ingest.tw_prices import DEFAULT_HISTORY_START

    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    key = get_settings().fred_api_key
    return update_calendar(
        engine, start=DEFAULT_HISTORY_START, fred=FredCalendarSource(key) if key else None
    )
