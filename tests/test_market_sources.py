"""市場指標來源的解析。樣本依 2026-12 實際回應的格式縮減而成，不連網。"""

from datetime import UTC, date, datetime

import pytest

from finance_monitor.ingest.market_sources import (
    parse_cbc_fx,
    parse_csindex_perf,
    parse_fred_csv,
    parse_sse_index,
    parse_yahoo_chart,
)
from finance_monitor.ingest.tw_sources import FormatError


def test_parse_fred_csv_skips_missing_values():
    text = "observation_date,DGS10\n2026-11-26,4.95\n2026-11-27,\n2026-11-28,.\n2026-11-30,4.93\n"
    bars = parse_fred_csv(text, "DGS10")
    assert [(b.date, b.close) for b in bars] == [
        (date(2026, 11, 26), 4.95),
        (date(2026, 11, 30), 4.93),
    ]
    assert bars[0].open is None


def test_parse_fred_csv_rejects_html():
    with pytest.raises(FormatError):
        parse_fred_csv("<html>blocked</html>", "DGS10")


def _yahoo(timestamps, closes, regular_start, regular_end, adj=None):
    n = len(timestamps)
    indicators = {
        "quote": [
            {"open": closes, "high": closes, "low": closes, "close": closes, "volume": [1] * n}
        ]
    }
    if adj is not None:
        indicators["adjclose"] = [{"adjclose": adj}]
    return {
        "chart": {
            "error": None,
            "result": [
                {
                    "meta": {
                        "exchangeTimezoneName": "America/New_York",
                        "currentTradingPeriod": {
                            "regular": {"start": regular_start, "end": regular_end}
                        },
                    },
                    "timestamp": timestamps,
                    "indicators": indicators,
                }
            ],
        }
    }


# 美東 09:30 開盤：2026-11-30 與 2026-12-01 的 bar（UTC 14:30）
NOV30 = int(datetime(2026, 11, 30, 14, 30, tzinfo=UTC).timestamp())
DEC01 = int(datetime(2026, 12, 1, 14, 30, tzinfo=UTC).timestamp())
DEC01_CLOSE = int(datetime(2026, 12, 1, 21, 0, tzinfo=UTC).timestamp())


def test_parse_yahoo_uses_exchange_dates_and_adjclose():
    payload = _yahoo([NOV30, DEC01], [365.0, None], DEC01, DEC01_CLOSE, adj=[360.0, None])
    after_close = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
    [bar] = parse_yahoo_chart(payload, "TSM", after_close)  # close 為 None 的列略過
    assert (bar.date, bar.close, bar.adj_close) == (date(2026, 11, 30), 365.0, 360.0)


def test_parse_yahoo_drops_bar_of_session_in_progress():
    payload = _yahoo([NOV30, DEC01], [365.0, 370.0], DEC01, DEC01_CLOSE)
    during = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
    assert [b.date for b in parse_yahoo_chart(payload, "TSM", during)] == [date(2026, 11, 30)]
    after = datetime(2026, 12, 1, 21, 30, tzinfo=UTC)
    assert len(parse_yahoo_chart(payload, "TSM", after)) == 2


def test_parse_yahoo_error():
    with pytest.raises(FormatError):
        parse_yahoo_chart({"chart": {"result": None, "error": {"code": "Not Found"}}}, "X", None)


CBC = {
    "data": {
        "structure": {"Table1": [{"data": "新台幣NTD/USD"}, {"data": "日圓JPY/USD"}]},
        "dataSets": [
            ["20261127", "32.935", "159.35"],
            ["20261128", "-", "159.10"],
            ["20261130", "32.946", "159.62"],
        ],
    }
}


def test_parse_cbc_fx_picks_column_by_name():
    bars = parse_cbc_fx(CBC, "新台幣NTD/USD")
    assert [(b.date, b.close) for b in bars] == [
        (date(2026, 11, 27), 32.935),
        (date(2026, 11, 30), 32.946),
    ]
    assert parse_cbc_fx(CBC, "日圓JPY/USD")[1].close == 159.10
    with pytest.raises(FormatError):
        parse_cbc_fx(CBC, "韓元KRW/USD")


def test_parse_sse_index_returns_current_and_last_week():
    payload = {
        "status": 1,
        "msg": "Successfully obtained index data",
        "data": {
            "currentDate": "2026-11-27",
            "lastDate": "2026-11-20",
            "lineDataList": [
                {"dataItemTypeName": "SCFI_T", "currentContent": 3569.5377, "lastContent": 3503.78},
                {"dataItemTypeName": "SCFI_EU", "currentContent": 1.0, "lastContent": 2.0},
            ],
        },
    }
    bars = parse_sse_index(payload, "scfi", "SCFI_T")
    assert [(b.date, b.close) for b in bars] == [
        (date(2026, 11, 20), 3503.78),
        (date(2026, 11, 27), 3569.5377),
    ]
    with pytest.raises(FormatError):
        parse_sse_index({"status": 0, "msg": "login required"}, "scfi", "SCFI_T")


def test_parse_csindex_drops_mislabelled_first_row():
    """起始日不是交易日時，第一列標成起始日、內容卻是下一個交易日。"""
    row = {"open": 4005.94, "high": 4020.0, "low": 4000.0, "close": 4016.92, "tradingVol": 1.0}
    payload = {
        "code": "200",
        "msg": "Success",
        "data": [
            {"tradeDate": "20261101", **row},
            {"tradeDate": "20261102", **row},
            {"tradeDate": "20261103", **row, "close": 4008.87},
        ],
    }
    bars = parse_csindex_perf(payload, "000300")
    assert [b.date for b in bars] == [date(2026, 11, 2), date(2026, 11, 3)]
