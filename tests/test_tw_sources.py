"""交易所回應的解析。樣本依 2026-12 實際回應的格式縮減而成，不連網。"""

from datetime import date

import pytest

from finance_monitor.ingest.tw_sources import (
    FormatError,
    parse_number,
    parse_tpex_capital_reduction,
    parse_tpex_ex_rights,
    parse_tpex_index_month,
    parse_tpex_stock_month,
    parse_tw_date,
    parse_twse_capital_reduction,
    parse_twse_daily,
    parse_twse_ex_rights,
    parse_twse_index_month,
    parse_twse_par_value_change,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("114/07/01", date(2025, 7, 1)),
        ("114年12月11日", date(2025, 12, 11)),
        ("1120213", date(2023, 2, 13)),
        ("2023/01/03", date(2023, 1, 3)),
        ("20230103", date(2023, 1, 3)),
        (" 115/11/02 ", date(2026, 11, 2)),
    ],
)
def test_parse_tw_date(text: str, expected: date):
    assert parse_tw_date(text) == expected


def test_parse_tw_date_rejects_garbage():
    with pytest.raises(FormatError):
        parse_tw_date("2025-W01")


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1,445.00", 1445.0), ("0.15", 0.15), ("--", None), ("---", None), ("", None), (None, None)],
)
def test_parse_number(text, expected):
    assert parse_number(text) == expected


TWSE_DAILY = {
    "stat": "OK",
    "tables": [
        {"title": "價格指數", "fields": ["指數", "收盤指數"], "data": [["加權指數", "1"]]},
        {
            "title": "每日收盤行情",
            "fields": [
                "證券代號",
                "證券名稱",
                "成交股數",
                "成交筆數",
                "成交金額",
                "開盤價",
                "最高價",
                "最低價",
                "收盤價",
                "漲跌(+/-)",
                "漲跌價差",
            ],
            "data": [
                ["2330", "台積電", "40,249,937", "1", "1", "2,270.00", "2,335.00", "2,270.00",
                 "2,280.00", "<p style= color:red>+</p>", "10.00"],
                ["9999", "沒成交", "0", "0", "0", "--", "--", "--", "--", "", "0.00"],
            ],
        },
    ],
}  # fmt: skip


def test_parse_twse_daily():
    bars = parse_twse_daily(TWSE_DAILY, date(2026, 12, 1))
    assert len(bars) == 1  # 沒成交的列略過
    bar = bars[0]
    assert (bar.code, bar.date, bar.open, bar.high, bar.close) == (
        "2330",
        date(2026, 12, 1),
        2270.0,
        2335.0,
        2280.0,
    )
    assert bar.volume == 40_249_937


def test_twse_holiday_returns_empty():
    assert parse_twse_daily({"stat": "很抱歉，沒有符合條件的資料!"}, date(2026, 1, 1)) == []


def test_renamed_fields_raise_format_error():
    payload = {
        "stat": "OK",
        "tables": [{"fields": ["代號", "收盤"], "data": [["2330", "1"]]}],
    }
    with pytest.raises(FormatError):
        parse_twse_daily(payload, date(2026, 12, 1))


def test_parse_twse_index_month():
    payload = {
        "stat": "OK",
        "fields": ["日期", "開盤指數", "最高指數", "最低指數", "收盤指數"],
        "data": [["115/11/02", "45,034.53", "45,156.17", "44,399.10", "44,920.14"]],
    }
    [bar] = parse_twse_index_month(payload, "TAIEX")
    assert (bar.code, bar.date, bar.open, bar.close, bar.volume) == (
        "TAIEX",
        date(2026, 11, 2),
        45034.53,
        44920.14,
        None,
    )


def test_parse_twse_adjustment_tables():
    ex = {
        "stat": "OK",
        "fields": ["資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價"],
        "data": [["114年12月11日", "2330", "台積電", "1,505.00", "1,499.99"]],
    }
    reduction = {
        "stat": "OK",
        "fields": ["恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價"],
        "data": [["114/06/23", "2371", "大同", "40.15", "41.73"]],
    }
    par_value = {
        "stat": "OK",
        "fields": ["恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價"],
        "data": [["114/08/25", "2327", "國巨", "546.00", "136.50"]],
    }
    [a] = parse_twse_ex_rights(ex)
    assert (a.code, a.ex_date, a.kind, a.prev_close, a.ref_price) == (
        "2330",
        date(2025, 12, 11),
        "ex_rights",
        1505.0,
        1499.99,
    )
    [b] = parse_twse_capital_reduction(reduction)
    assert (b.code, b.ex_date, b.kind) == ("2371", date(2025, 6, 23), "capital_reduction")
    [c] = parse_twse_par_value_change(par_value)
    assert (c.code, c.kind, c.ref_price / c.prev_close) == ("2327", "par_value_change", 0.25)


@pytest.mark.parametrize("volume_field", ["成交張數", "成交仟股"])
def test_parse_tpex_stock_month(volume_field: str):
    payload = {
        "stat": "ok",
        "tables": [
            {
                "fields": [
                    "日 期",
                    volume_field,
                    "成交仟元",
                    "開盤",
                    "最高",
                    "最低",
                    "收盤",
                    "漲跌",
                ],
                "data": [
                    ["114/07/03", "31,615", "1", "101.50", "105.00", "100.00", "103.50", "3.00"],
                    ["114/07/04", "18,911", "1", "96.00", "97.90", "93.60", "94.00", "除息"],
                ],
            }
        ],
    }
    bars = parse_tpex_stock_month(payload, "5347")
    assert [b.date for b in bars] == [date(2025, 7, 3), date(2025, 7, 4)]
    assert bars[0].volume == 31_615_000  # 單位是 1,000 股
    assert bars[1].close == 94.0


def test_parse_tpex_index_month():
    payload = {
        "stat": "ok",
        "tables": [
            {
                "fields": ["日期", "開市", "最高", "最低", "收市", "漲/跌"],
                "data": [["2023/01/03", "180.35", "182.53", "180.32", "182.53", "2.19"]],
            }
        ],
    }
    [bar] = parse_tpex_index_month(payload, "TPEX")
    assert (bar.date, bar.close) == (date(2023, 1, 3), 182.53)


def test_parse_tpex_adjustment_tables():
    ex = {
        "stat": "ok",
        "tables": [
            {
                "fields": ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價"],
                "data": [["114/07/04", "5347", "世界              ", "103.50", "99.00"]],
            }
        ],
    }
    reduction = {
        "stat": "ok",
        "tables": [
            {
                "fields": [
                    "恢復買賣日期",
                    "股票代號",
                    "名稱",
                    "最後交易日之收盤價格",
                    "減資恢復買賣開始日參考價格",
                ],
                "data": [["1120213", "3085", "新零售", "11.00", "22.00"]],
            }
        ],
    }
    empty = {"stat": "ok", "tables": [{"fields": ["恢復買賣日期"], "data": []}]}
    [a] = parse_tpex_ex_rights(ex)
    assert (a.code, a.ex_date, a.prev_close, a.ref_price) == ("5347", date(2025, 7, 4), 103.5, 99.0)
    [b] = parse_tpex_capital_reduction(reduction)
    assert (b.code, b.ex_date, b.kind) == ("3085", date(2023, 2, 13), "capital_reduction")
    assert parse_tpex_capital_reduction(empty) == []
