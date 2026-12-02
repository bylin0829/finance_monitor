"""經濟行事曆：來源解析、規則推算與同步（改期時刪除未來排程）。不連網。"""

from datetime import UTC, date, datetime, time

import httpx
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import CalendarEvent
from finance_monitor.ingest.calendar import (
    GDP_RELEASE,
    INDICATORS,
    PCE_RELEASE,
    FredCalendarSource,
    at_new_york,
    first_business_days,
    parse_fomc_calendar,
    parse_fred_release_dates,
    parse_ics_events,
    sync_indicator,
    update_calendar,
)
from finance_monitor.ingest.http import ThrottledClient
from finance_monitor.ingest.tw_sources import FormatError

ICS = (
    "BEGIN:VCALENDAR\r\n"
    "BEGIN:VEVENT\r\n"
    "SUMMARY:Gross Domestic Product\\, 4th Quarter and Year 2024 (Advance Estima\r\n"
    " te)\r\n"
    "DTSTART;VALUE=DATE-TIME:20250130T133000Z\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "SUMMARY:Gross Domestic Product by State and Personal Income by State\\, 3rd Q\r\n"
    " uarter 2025\r\n"
    "DTSTART;VALUE=DATE-TIME:20251226T150000Z\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "SUMMARY:GDP (Second Estimate)\\, Corporate Profits\r\n"
    "DTSTART:20250227T133000Z\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "SUMMARY:Personal Income and Outlays\\, December 2024\r\n"
    "DTSTART;VALUE=DATE-TIME:20250131T133000Z\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "SUMMARY:Distribution of U.S. Personal Income\r\n"
    "DTSTART;VALUE=DATE-TIME:20251212T150000Z\r\n"
    "END:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


def test_parse_ics_unfolds_and_unescapes():
    events = parse_ics_events(ICS)
    assert events[0] == (
        "Gross Domestic Product, 4th Quarter and Year 2024 (Advance Estimate)",
        datetime(2025, 1, 30, 13, 30, tzinfo=UTC),
    )
    assert len(events) == 5


def test_bea_patterns_pick_national_gdp_and_pce_only():
    import re

    events = parse_ics_events(ICS)
    gdp = [t for s, t in events if re.search(GDP_RELEASE, s)]
    pce = [t for s, t in events if re.search(PCE_RELEASE, s)]
    assert gdp == [
        datetime(2025, 1, 30, 13, 30, tzinfo=UTC),
        datetime(2025, 2, 27, 13, 30, tzinfo=UTC),
    ]
    assert pce == [datetime(2025, 1, 31, 13, 30, tzinfo=UTC)]


FOMC_HTML = """
<div class="panel-heading"><h4><a id="1">2026 FOMC Meetings</a></h4></div>
<div class="row fomc-meeting">
  <div class="fomc-meeting__month col-xs-5"><strong>January</strong></div>
  <div class="fomc-meeting__date col-xs-4">27-28</div>
</div>
<div class="row fomc-meeting">
  <div class="fomc-meeting--shaded fomc-meeting__month col-xs-5"><strong>Apr/May</strong></div>
  <div class="fomc-meeting__date col-xs-4">30-1*</div>
</div>
<div class="row fomc-meeting">
  <div class="fomc-meeting__month col-xs-5"><strong>March</strong></div>
  <div class="fomc-meeting__date col-xs-4">3 (unscheduled)</div>
</div>
<div class="panel-heading"><h4><a id="2">2027 FOMC Meetings</a></h4></div>
<div class="row fomc-meeting">
  <div class="fomc-meeting__month col-xs-5"><strong>December</strong></div>
  <div class="fomc-meeting__date col-xs-4">14-15*</div>
</div>
"""


def test_parse_fomc_calendar():
    assert parse_fomc_calendar(FOMC_HTML) == [
        date(2026, 1, 28),
        date(2026, 5, 1),
        date(2027, 12, 15),
    ]
    with pytest.raises(FormatError):
        parse_fomc_calendar("<html>maintenance</html>")


def test_fomc_statement_time_follows_daylight_saving():
    # 美東 14:00：冬令 = UTC 19:00，夏令 = UTC 18:00
    assert at_new_york(date(2026, 1, 28), time(14)) == datetime(2026, 1, 28, 19, tzinfo=UTC)
    assert at_new_york(date(2026, 6, 17), time(14)) == datetime(2026, 6, 17, 18, tzinfo=UTC)


def test_first_business_days_skip_weekends_and_holidays():
    days = first_business_days(date(2023, 1, 1), date(2025, 12, 31))
    assert date(2023, 1, 3) in days  # 元旦是週日，1/2 補假
    assert date(2025, 9, 2) in days  # 9/1 是勞動節
    assert date(2025, 11, 3) in days  # 11/1 是週六
    assert len(days) == 36


def test_parse_fred_release_dates():
    payload = {
        "release_dates": [
            {"release_id": 10, "date": d} for d in ("2022-12-13", "2023-01-12", "2027-01-13")
        ]
    }
    assert parse_fred_release_dates(payload, date(2023, 1, 1)) == [
        date(2023, 1, 12),
        date(2027, 1, 13),
    ]
    with pytest.raises(FormatError):
        parse_fred_release_dates({"error_message": "Bad Request"}, date(2023, 1, 1))


def _fred_client(release_name: str) -> ThrottledClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/release"):
            return httpx.Response(200, json={"releases": [{"id": 10, "name": release_name}]})
        return httpx.Response(
            200, json={"release_dates": [{"release_id": 10, "date": "2027-01-13"}]}
        )

    return ThrottledClient(
        0, retries=0, client=httpx.Client(transport=httpx.MockTransport(handler))
    )


def test_fred_source_checks_release_name():
    ok = FredCalendarSource("key", http=_fred_client("Consumer Price Index"))
    assert ok.release_dates("10:Consumer Price Index", date(2023, 1, 1)) == [date(2027, 1, 13)]
    wrong = FredCalendarSource("key", http=_fred_client("Producer Price Index"))
    with pytest.raises(FormatError, match="預期"):
        wrong.release_dates("10:Consumer Price Index", date(2023, 1, 1))


# ---------- 同步 ----------

FOMC = next(i for i in INDICATORS if i.code == "FOMC")
NOW = datetime(2026, 12, 2, tzinfo=UTC)
PAST = datetime(2026, 10, 28, 18, tzinfo=UTC)
FUTURE_A = datetime(2026, 12, 9, 19, tzinfo=UTC)
FUTURE_B = datetime(2027, 1, 27, 19, tzinfo=UTC)
MOVED_B = datetime(2027, 1, 28, 19, tzinfo=UTC)


def _times(engine: Engine) -> list[datetime]:
    with Session(engine) as session:
        return sorted(session.scalars(select(CalendarEvent.scheduled_at)))


@pytest.mark.db
def test_sync_adds_and_removes_rescheduled_future_events(fresh_engine: Engine):
    with Session(fresh_engine) as session, session.begin():
        assert sync_indicator(session, FOMC, [PAST, FUTURE_A, FUTURE_B], now=NOW) == (3, 0)
    # 1 月會議改期；來源不再列出過去的會議也不刪
    with Session(fresh_engine) as session, session.begin():
        assert sync_indicator(session, FOMC, [FUTURE_A, MOVED_B], now=NOW) == (1, 1)
    assert _times(fresh_engine) == [PAST, FUTURE_A, MOVED_B]
    with Session(fresh_engine) as session:
        row = session.scalar(select(CalendarEvent).where(CalendarEvent.scheduled_at == FUTURE_A))
        assert (row.kind, row.indicator) == ("central_bank", "FOMC")


@pytest.mark.db
def test_sync_keeps_future_events_that_already_have_data(fresh_engine: Engine):
    with Session(fresh_engine) as session, session.begin():
        sync_indicator(session, FOMC, [FUTURE_A], now=NOW)
        session.scalar(select(CalendarEvent)).actual = 3.5  # 已有實際值的排程不刪
    with Session(fresh_engine) as session, session.begin():
        assert sync_indicator(session, FOMC, [], now=NOW) == (0, 0)
    assert _times(fresh_engine) == [FUTURE_A]


class FakeBea:
    def matching(self, pattern: str) -> list[datetime]:
        return [datetime(2025, 1, 30, 13, 30, tzinfo=UTC)]


class FakeFomc:
    def meetings(self) -> list[date]:
        return [date(2026, 12, 9)]


@pytest.mark.db
def test_update_calendar_skips_fred_without_key(fresh_engine: Engine):
    summary = update_calendar(
        fresh_engine, start=date(2025, 1, 1), fred=None, bea=FakeBea(), fomc=FakeFomc(), now=NOW
    )
    assert set(summary.skipped) == {"US_CPI", "US_NFP"}
    assert summary.added["US_GDP"] == summary.added["US_PCE"] == summary.added["FOMC"] == 1
    assert summary.added["US_ISM_MFG"] > 20  # 2025-01 起到一年多以後的每月第一個營業日
