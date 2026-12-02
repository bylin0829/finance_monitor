"""大廠財報日：EDGAR 與 Nasdaq 的解析、預估日期被實際送件時間取代的同步。不連網。"""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import CalendarEvent
from finance_monitor.ingest.earnings import (
    EdgarSource,
    NasdaqCalendarSource,
    parse_edgar_earnings,
    parse_nasdaq_rows,
    split_preliminary,
    update_earnings,
)
from finance_monitor.ingest.http import FetchError
from finance_monitor.ingest.rss import read_feeds
from finance_monitor.ingest.tw_sources import FormatError
from finance_monitor.universe import Company, read_companies, sync_companies

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
NVDA = Company("NVDA", "NVIDIA", [], "NVDA", "0001045810")
ASML = Company("ASML", "ASML", [], "ASML", None)
SAMSUNG = Company("SAMSUNG", "Samsung Electronics", [], None, None)

HISTORY = datetime(2026, 11, 17, 21, 20, 51, tzinfo=UTC)
ESTIMATE = datetime(2027, 2, 24, 21, 30, tzinfo=UTC)


def test_checked_in_companies_are_valid():
    companies = read_companies()
    assert len(companies) == 30
    assert {f.entity for f in read_feeds() if f.kind == "ir"} <= {c.id for c in companies}


def test_parse_edgar_keeps_only_earnings_8k_after_start():
    block = {
        "form": ["8-K", "8-K", "10-Q", "8-K", "8-K"],
        "items": ["2.02,9.01", "5.02", "", "1.01,2.02", "12.02"],
        "filingDate": ["2026-11-17", "2026-11-18", "2026-11-17", "2022-11-16", "2026-08-26"],
        "acceptanceDateTime": [
            "2026-11-17T21:20:51.000Z",
            "2026-11-18T01:00:00.000Z",
            "2026-11-17T21:30:00.000Z",
            "2022-11-16T21:00:00.000Z",
            "2026-08-26T20:00:00.000Z",
        ],
    }
    assert parse_edgar_earnings(block, date(2023, 1, 1)) == [HISTORY]
    with pytest.raises(FormatError):
        parse_edgar_earnings({"form": []}, date(2023, 1, 1))


def test_parse_nasdaq_rows_estimates_time_from_session():
    payload = {
        "data": {
            "rows": [
                {"symbol": "nvda", "time": "time-after-hours"},
                {"symbol": "BA", "time": "time-pre-market"},
                {"symbol": "ASML", "time": "time-not-supplied"},
            ]
        }
    }
    rows = parse_nasdaq_rows(payload, date(2026, 12, 10))
    assert rows["BA"] == datetime(2026, 12, 10, 13, 0, tzinfo=UTC)  # 美東 08:00
    assert rows["NVDA"] == datetime(2026, 12, 10, 21, 30, tzinfo=UTC)  # 美東 16:30
    assert rows["ASML"] == rows["NVDA"]


def test_parse_nasdaq_rows_handles_empty_days_and_format_change():
    assert parse_nasdaq_rows({"data": {"rows": None}}, date(2026, 12, 6)) == {}
    no_record = {"data": None, "status": {"bCodeMessage": [{"code": 1002}]}}
    assert parse_nasdaq_rows(no_record, date(2026, 12, 25)) == {}
    other = {"data": None, "status": {"bCodeMessage": [{"code": 9}]}}
    with pytest.raises(FormatError):
        parse_nasdaq_rows(other, date(2026, 1, 1))


class FakeHttp:
    def __init__(self, pages: dict[str, dict]) -> None:
        self.pages = pages

    def get_json(self, url: str, params: dict[str, str]) -> dict:
        return self.pages[url.rsplit("/", 1)[1]]


def test_edgar_reads_older_filing_files_only_when_they_reach_start():
    def block(day: str) -> dict:
        return {
            "form": ["8-K"],
            "items": ["2.02"],
            "filingDate": [day],
            "acceptanceDateTime": [f"{day}T21:00:00.000Z"],
        }

    pages = {
        "CIK0001045810.json": {
            "filings": {
                "recent": block("2026-11-17"),
                "files": [
                    {"name": "older-1.json", "filingTo": "2024-01-31"},
                    {"name": "older-2.json", "filingTo": "2020-09-16"},
                ],
            }
        },
        "older-1.json": block("2023-08-23"),
    }  # older-2 不在 pages：被讀取就會 KeyError
    source = EdgarSource("x@example.com", http=FakeHttp(pages))  # type: ignore[arg-type]
    assert source.earnings_filings("0001045810", date(2023, 1, 1)) == [
        datetime(2023, 8, 23, 21, tzinfo=UTC),
        datetime(2026, 11, 17, 21, tzinfo=UTC),
    ]


class FakeEdgar:
    def __init__(self, filings: list[datetime]) -> None:
        self.filings = filings

    def earnings_filings(self, cik: str, start: date) -> list[datetime]:
        return self.filings


class FakeNasdaq:
    def __init__(self, upcoming: dict[str, list[datetime]] | Exception) -> None:
        self.result = upcoming

    def upcoming(self, symbols, first, days):
        if isinstance(self.result, Exception):
            raise self.result
        return {s: self.result.get(s, []) for s in symbols}


def _run(engine: Engine, edgar, nasdaq, now: datetime = NOW):
    companies = [NVDA, ASML, SAMSUNG]
    with Session(engine) as session, session.begin():
        sync_companies(session, companies)
    return update_earnings(
        engine, companies, start=date(2023, 1, 1), edgar=edgar, nasdaq=nasdaq, now=now
    )


def _times(engine: Engine, entity: str = "NVDA") -> list[datetime]:
    with Session(engine) as session:
        rows = session.scalars(
            select(CalendarEvent)
            .where(CalendarEvent.entity_id == entity)
            .order_by(CalendarEvent.scheduled_at)
        ).all()
        assert all(r.kind == "earnings" and r.indicator == f"EARN:{entity}" for r in rows)
        return [r.scheduled_at for r in rows]


def test_sync_writes_history_and_estimates_and_skips_unlisted_companies(fresh_engine: Engine):
    summary = _run(
        fresh_engine,
        FakeEdgar([HISTORY]),
        FakeNasdaq({"NVDA": [ESTIMATE], "ASML": [ESTIMATE]}),
    )
    assert _times(fresh_engine) == [HISTORY, ESTIMATE]
    assert _times(fresh_engine, "ASML") == [ESTIMATE]
    assert "EARN:SAMSUNG" not in summary.added


def test_actual_filing_replaces_the_estimate_even_after_it_passed(fresh_engine: Engine):
    _run(fresh_engine, FakeEdgar([HISTORY]), FakeNasdaq({"NVDA": [ESTIMATE]}))
    actual = ESTIMATE - timedelta(minutes=55)  # 實際送件比預估早一點
    after = ESTIMATE + timedelta(days=1)
    _run(fresh_engine, FakeEdgar([HISTORY, actual]), FakeNasdaq({}), now=after)
    assert _times(fresh_engine) == [HISTORY, actual]


def test_rescheduled_estimate_is_replaced(fresh_engine: Engine):
    soon, moved = NOW + timedelta(days=20), NOW + timedelta(days=27)  # 都在掃描範圍內
    _run(fresh_engine, FakeEdgar([]), FakeNasdaq({"NVDA": [soon]}))
    _run(fresh_engine, FakeEdgar([]), FakeNasdaq({"NVDA": [moved]}))
    assert _times(fresh_engine) == [moved]


def test_estimate_beyond_scan_range_is_not_deleted(fresh_engine: Engine):
    _run(fresh_engine, FakeEdgar([]), FakeNasdaq({"NVDA": [ESTIMATE]}))
    _run(fresh_engine, FakeEdgar([]), FakeNasdaq({}))  # ESTIMATE 在 60 天之外，Nasdaq 本來就沒列
    assert _times(fresh_engine) == [ESTIMATE]


def test_nasdaq_failure_keeps_future_rows(fresh_engine: Engine):
    _run(fresh_engine, FakeEdgar([]), FakeNasdaq({"NVDA": [ESTIMATE]}))
    summary = _run(fresh_engine, FakeEdgar([HISTORY]), FakeNasdaq(FetchError("down")))
    assert "nasdaq" in summary.skipped
    assert _times(fresh_engine) == [HISTORY, ESTIMATE]


def test_without_contact_email_edgar_companies_are_left_alone(fresh_engine: Engine):
    _run(fresh_engine, FakeEdgar([HISTORY]), FakeNasdaq({"NVDA": [ESTIMATE]}))
    summary = _run(fresh_engine, None, FakeNasdaq({"NVDA": [ESTIMATE]}))
    assert summary.skipped["edgar"] == "沒有設定 CONTACT_EMAIL"
    assert len(_times(fresh_engine)) == 2


def test_edgar_failure_skips_only_that_company(fresh_engine: Engine):
    class Broken:
        def earnings_filings(self, cik, start):
            raise FetchError("boom")

    summary = _run(fresh_engine, Broken(), FakeNasdaq({"ASML": [ESTIMATE]}))
    assert "EARN:NVDA" in summary.skipped
    assert _times(fresh_engine, "ASML") == [ESTIMATE]


def test_nasdaq_source_scans_weekdays_only():
    class Http:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get_json(self, url, params):
            self.calls.append(params["date"])
            return {"data": {"rows": [{"symbol": "NVDA", "time": "time-after-hours"}]}}

    http = Http()
    source = NasdaqCalendarSource(http=http)  # type: ignore[arg-type]
    found = source.upcoming({"NVDA"}, date(2026, 12, 4), 5)  # 週五到下週二
    assert http.calls == ["2026-12-04", "2026-12-07", "2026-12-08"]
    assert len(found["NVDA"]) == 3


def test_split_preliminary_drops_deliveries_and_preannouncements():
    deliveries = datetime(2026, 10, 2, 13, 4, tzinfo=UTC)
    earnings = datetime(2026, 10, 21, 20, 41, tzinfo=UTC)
    next_deliveries = datetime(2027, 1, 4, 13, 0, tzinfo=UTC)
    next_estimate = datetime(2027, 1, 27, 21, 30, tzinfo=UTC)
    results, prelim = split_preliminary([deliveries, earnings, next_deliveries], [next_estimate])
    assert results == [earnings]
    assert prelim == [deliveries, next_deliveries]


def test_preannouncement_written_earlier_is_removed(fresh_engine: Engine):
    prelim = datetime(2026, 10, 20, 20, 44, tzinfo=UTC)
    _run(fresh_engine, FakeEdgar([prelim]), FakeNasdaq({}))  # 當時只看到預告
    actual = datetime(2026, 11, 3, 21, 31, tzinfo=UTC)
    _run(fresh_engine, FakeEdgar([prelim, actual]), FakeNasdaq({}))
    assert _times(fresh_engine) == [actual]
