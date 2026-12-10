"""外資籌碼的來源解析與擷取。樣本依 2026-12 實際回應的格式縮減而成，不連網。"""

from datetime import date

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.db.models import ChipFetch, InstitutionalFlow, MarketQuote, TwStock
from finance_monitor.ingest.chip_sources import (
    Flow,
    Holding,
    Quote,
    is_common_stock,
    parse_tpex_flows,
    parse_tpex_holdings,
    parse_tpex_quotes,
    parse_twse_flows,
    parse_twse_holdings,
    parse_twse_quotes,
)
from finance_monitor.ingest.chips import update_chips
from finance_monitor.ingest.tw_sources import FormatError


@pytest.mark.parametrize(
    ("code", "expected"),
    [("2330", True), ("8455", True), ("0050", False), ("00981A", False), ("2881A", False)],
)
def test_is_common_stock(code: str, expected: bool):
    assert is_common_stock(code) is expected


TWSE_QUOTES = {
    "stat": "OK",
    "tables": [
        {"title": "價格指數", "fields": ["指數", "收盤指數"], "data": [["寶島股價指數", "1"]]},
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
                "最後揭示買價",
            ],
            "data": [
                [
                    "0050",
                    "元大台灣50",
                    "1,000",
                    "1",
                    "50,000",
                    "50",
                    "50",
                    "50",
                    "50",
                    "<p style= color:red>+</p>",
                    "1.00",
                    "50",
                ],
                [
                    "2330",
                    "台積電",
                    "29,219,904",
                    "89,415",
                    "70,861,766,012",
                    "2,425.00",
                    "2,440.00",
                    "2,410.00",
                    "2,425.00",
                    "<p style= color:red>+</p>",
                    "45.00",
                    "2,425",
                ],
                [
                    "1101",
                    "台泥",
                    "100",
                    "1",
                    "2,480",
                    "24.65",
                    "25.20",
                    "24.45",
                    "24.85",
                    "<p style= color:green>-</p>",
                    "0.20",
                    "24.85",
                ],
                [
                    "1102",
                    "亞泥",
                    "100",
                    "1",
                    "3,300",
                    "33",
                    "33",
                    "33",
                    "33",
                    "<p> </p>",
                    "0.00",
                    "33",
                ],
                [
                    "1103",
                    "嘉泥",
                    "100",
                    "1",
                    "1,240",
                    "12.4",
                    "12.4",
                    "12.4",
                    "12.4",
                    "<p>X</p>",
                    "0.00",
                    "12.4",
                ],
                ["1104", "環泥", "0", "0", "0", "--", "--", "--", "--", "<p> </p>", "0.00", "--"],
            ],
        },  # fmt: skip
    ],
}


def test_parse_twse_quotes():
    quotes = {q.code: q for q in parse_twse_quotes(TWSE_QUOTES)}
    assert set(quotes) == {"2330", "1101", "1102", "1103"}  # 排除 ETF 與沒有成交的
    assert quotes["2330"].ref_price == 2380.0
    assert quotes["2330"].value == 70_861_766_012
    assert quotes["1101"].ref_price == 25.05  # 綠色是下跌
    assert quotes["1102"].ref_price == 33.0  # 平盤
    assert quotes["1103"].ref_price is None  # 不比價


TPEX_QUOTES = {
    "stat": "ok",
    "tables": [
        {
            "title": "上櫃股票行情",
            "fields": [
                "代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數",
                "成交金額(元)", "成交筆數", "發行股數", "次日 參考價", "次日 漲停價",
            ],
            "data": [
                ["5236", "凌陽創新", "169.00", "除息 ", "172.50", "173.00", "168.50", "170",
                 "672,402", "114,724,626", "1", "1", "169.00", "185.5"],
                ["8069", "元太", "200.00", "-2.50", "201", "202", "199", "200", "1,000",
                 "200,000", "1", "1", "200.00", "220"],
                ["006201", "元大富櫃50", "50.50", "+0.95", "49.9", "50.8", "49.9", "50", "1",
                 "50", "1", "1", "50.50", "55"],
            ],
        },
        {
            "title": "管理股票",
            "fields": [
                "代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數",
                "成交金額(元)", "成交筆數", "發行股數", "次日 參考價", "次日 漲停價",
            ],
            "data": [["1258", "其祥-KY", "10.00", "0.00", "10", "10", "10", "10", "1,000",
                      "10,000", "1", "1", "10.00", "11"]],
        },
    ],
}  # fmt: skip


def test_parse_tpex_quotes_handles_ex_dividend_and_extra_tables():
    quotes = {q.code: q for q in parse_tpex_quotes(TPEX_QUOTES)}
    assert set(quotes) == {"5236", "8069", "1258"}
    assert quotes["5236"].ref_price is None and quotes["5236"].next_ref == 169.0
    assert quotes["8069"].ref_price == 202.5


T86 = {
    "stat": "OK",
    "fields": [
        "證券代號", "證券名稱", "外陸資買進股數(不含外資自營商)", "外陸資賣出股數(不含外資自營商)",
        "外陸資買賣超股數(不含外資自營商)", "外資自營商買進股數", "外資自營商賣出股數",
        "外資自營商買賣超股數", "投信買進股數", "投信賣出股數", "投信買賣超股數",
        "自營商買賣超股數",
        "三大法人買賣超股數",
    ],
    "data": [
        ["2330", "台積電          ", "13,966,643", "20,814,660", "-6,848,017", "0", "0", "0",
         "61,411", "398,048", "-336,637", "-634,277", "-7,818,931"],
        ["00981A", "主動統一", "1", "0", "1", "0", "0", "0", "0", "0", "0", "0", "1"],
    ],
}  # fmt: skip


def test_parse_twse_flows():
    (flow,) = parse_twse_flows(T86)
    assert flow == Flow("2330", "台積電", 13_966_643, 20_814_660, -6_848_017, 0, -336_637,
                        -634_277, -7_818_931)  # fmt: skip


def test_twse_holiday_is_empty():
    assert parse_twse_flows({"stat": "很抱歉，沒有符合條件的資料!"}) == []


def _tpex_flows(row: list[str]) -> dict:
    fields = [
        "代號",
        "名稱",
        *(["買進股數", "賣出股數", "買賣超股數"] * 7),
        "三大法人買賣超股數合計",
    ]
    return {"stat": "ok", "tables": [{"fields": fields, "data": [row]}]}


TPEX_ROW = [
    "1240", "茂生農經",
    "5,000", "1,000", "4,000",  # 外資及陸資（不含外資自營商）
    "0", "0", "0",  # 外資自營商
    "5,000", "1,000", "4,000",  # 外資及陸資合計
    "0", "2,000", "-2,000",  # 投信
    "0", "0", "0",  # 自營商（自行買賣）
    "300", "100", "200",  # 自營商（避險）
    "300", "100", "200",  # 自營商合計
    "2,200",
]  # fmt: skip


def test_parse_tpex_flows_by_position_with_checks():
    (flow,) = parse_tpex_flows(_tpex_flows(TPEX_ROW))
    assert (flow.foreign_net, flow.trust_net, flow.dealer_net, flow.total_net) == (
        4000, -2000, 200, 2200,
    )  # fmt: skip
    bad = [*TPEX_ROW[:-1], "9,999"]
    with pytest.raises(FormatError):
        parse_tpex_flows(_tpex_flows(bad))
    payload = _tpex_flows(TPEX_ROW)
    payload["tables"][0]["fields"][2] = "外資買進股數"
    with pytest.raises(FormatError):
        parse_tpex_flows(payload)


def test_parse_holdings():
    twse = {
        "stat": "OK",
        "fields": [
            "證券代號", "證券名稱", "國際證券編碼", "發行股數", "外資及陸資尚可投資股數",
            "全體外資及陸資持有股數", "外資及陸資尚可投資比率", "全體外資及陸資持股比率",
            "外資及陸資共用法令投資上限比率", "陸資法令投資上限比率",
        ],
        "data": [["2330", "台積電", "TW0002330008", "25,932,364,970", "8,410,178,854",
                  "17,522,186,116", 32.43, 67.56, "100.00", "100.00"]],
    }  # fmt: skip
    (h,) = parse_twse_holdings(twse)
    assert h.foreign_shares == 17_522_186_116 and h.foreign_ratio == pytest.approx(0.6756)
    tpex = {
        "stat": "ok",
        "tables": [{
            "fields": [
                "排行", "代號", "名稱", "發行股數(A)", "僑外資及陸資尚可投資股數B=A*F-C",
                "僑外資及陸資持有股數(C)", "僑外資及陸資尚可投資比率(D=B/A)",
                "僑外資及陸資持股比率(E=C/A)", "法令投資上限比率(F)", "備註",
            ],
            "data": [["1", "8455", "大拓-KY", "25,219,056", "3,081,740", "22,137,316", "12.22%",
                      "87.78%", "100%", ""]],
        }],
    }  # fmt: skip
    (h,) = parse_tpex_holdings(tpex)
    assert h.foreign_ratio == pytest.approx(0.8778) and h.limit_ratio == 1.0


# ---------- 擷取 ----------


class FakeSource:
    def __init__(self, market: str, days: dict[date, dict[str, list]]):
        self.market = market
        self.days = days
        self.calls: list[tuple[str, date]] = []

    def _get(self, kind: str, day: date) -> list:
        self.calls.append((kind, day))
        return self.days.get(day, {}).get(kind, [])

    def quotes(self, day):
        return self._get("quotes", day)

    def flows(self, day):
        return self._get("flows", day)

    def holdings(self, day):
        return self._get("holdings", day)


def _data(code: str, name: str, *, flows: bool = True) -> dict[str, list]:
    return {
        "quotes": [Quote(code, name, 10, 10, 10, 10, 10, None, 1000, 10000)],
        "flows": [Flow(code, name, 100, 0, 100, 0, 0, 0, 100)] if flows else [],
        "holdings": [Holding(code, name, 1000, 100, 0.1, 1.0)],
    }


@pytest.mark.db
def test_update_chips_marks_holidays_and_skips_done(fresh_engine: Engine):
    mon, tue, wed, thu = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5)
    twse = FakeSource(
        "TWSE",
        {
            mon: _data("2330", "台積電"),
            # 週二休市（沒有行情）
            wed: _data("2330", "台積電", flows=False),  # 行情有、買賣超還沒有
            thu: _data("2330", "台積電"),
        },
    )
    tpex = FakeSource("TPEx", {mon: _data("8069", "元太"), wed: _data("8069", "元太")})
    summary = update_chips(fresh_engine, mon, thu, sources=[twse, tpex], today=thu)
    assert summary.days == 3 and summary.holidays == 1
    # 今天（thu）櫃買中心還沒公布、週三證交所的買賣超是空的：都不記錄，下次再抓
    assert ("tpex_quotes", thu) in summary.pending and ("twse_flows", wed) in summary.pending
    with Session(fresh_engine) as s:
        marks = {(f.source, f.date): f.rows for f in s.scalars(select(ChipFetch))}
        assert marks[("twse_quotes", tue)] == 0 and marks[("tpex_flows", tue)] == 0
        assert ("twse_flows", wed) not in marks and ("twse_holdings", wed) in marks
        assert s.get(TwStock, "8069").market == "TPEx"
        assert s.scalar(select(MarketQuote.close).where(MarketQuote.code == "2330")) == 10
        assert len(s.scalars(select(InstitutionalFlow)).all()) == 4  # 證交所週一、四；櫃買週一、三

    # 第二次只重抓沒記錄的：週三的證交所買賣超、週四的櫃買中心
    twse.calls.clear()
    tpex.calls.clear()
    twse.days[wed] = _data("2330", "台積電")
    update_chips(fresh_engine, mon, thu, sources=[twse, tpex], today=thu)
    assert twse.calls == [("flows", wed)]
    assert tpex.calls == [("quotes", thu)]
