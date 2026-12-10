"""外資籌碼的來源：證交所與櫃買中心的全市場日行情、三大法人買賣超、外資持股（spec v0.26）。

每個介面一天一個請求涵蓋整個市場（2026-12 實測，歷史日期也查得到）：

| 資料 | 證交所（上市） | 櫃買中心（上櫃） |
| --- | --- | --- |
| 日行情 | afterTrading/MI_INDEX | afterTrading/dailyQuotes（含權證，約 1.5 MB） |
| 三大法人買賣超 | fund/T86 | insti/dailyTrade |
| 外資持股 | fund/MI_QFIIS | insti/qfii（每天 18:00 與 22:00 更新） |

只留普通股：代號 4 碼、不是 0 開頭（排除 ETF、權證、特別股、債券）。

欄位依名稱取值（tw_sources 的慣例）。例外是櫃買中心的三大法人表：欄位名稱重複（「買進股數」
出現 7 次），只能依位置取，所以先核對整串欄位名稱，再檢查各組的加總，對不上就拋 FormatError。
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any

from finance_monitor.ingest.http import ThrottledClient
from finance_monitor.ingest.tw_sources import (
    TPEX_BASE,
    TPEX_MIN_INTERVAL,
    TWSE_BASE,
    TWSE_MIN_INTERVAL,
    FormatError,
    _norm,
    _records,
    _slash,
    _ymd,
    parse_number,
)

TWSE, TPEX = "TWSE", "TPEx"
KINDS = ("quotes", "flows", "holdings")
_COMMON = re.compile(r"[1-9]\d{3}")
_TAG = re.compile(r"<[^>]+>")


def is_common_stock(code: str) -> bool:
    return bool(_COMMON.fullmatch(code.strip()))


@dataclass(frozen=True)
class Quote:
    code: str
    name: str
    open: float | None
    high: float | None
    low: float | None
    close: float
    ref_price: float | None  # 當天參考價：收盤價 − 漲跌；不比價或「除息」時是 None
    next_ref: float | None  # 次日參考價（只有櫃買中心有）
    volume: float
    value: float


@dataclass(frozen=True)
class Flow:
    code: str
    name: str
    foreign_buy: int
    foreign_sell: int
    foreign_net: int  # 外資及陸資，不含外資自營商
    foreign_dealer_net: int
    trust_net: int
    dealer_net: int
    total_net: int


@dataclass(frozen=True)
class Holding:
    code: str
    name: str
    shares_issued: int
    foreign_shares: int
    foreign_ratio: float  # 0–1
    limit_ratio: float | None  # 0–1


def _int(text: Any) -> int:
    value = parse_number(text)
    if value is None:
        raise FormatError(f"預期是數字：{text!r}")
    return round(value)


def _ratio(text: Any) -> float | None:
    """「67.56」「12.22%」→ 0.6756、0.1222。"""
    value = parse_number(str(text).replace("%", "")) if text is not None else None
    return None if value is None else value / 100


def _all_records(payload: dict[str, Any], required: Iterable[str]) -> list[dict[str, str]]:
    """和 _records 一樣，但合併所有含有 required 欄位的表格（櫃買中心把管理股票另列一表）。"""
    required = tuple(required)
    tables = payload.get("tables") or [payload]
    rows: list[dict[str, str]] = []
    found = False
    for table in tables:
        fields = [_norm(f) for f in table.get("fields") or []]
        if all(r in fields for r in required):
            found = True
            rows += [dict(zip(fields, row, strict=False)) for row in table.get("data") or []]
    if not found:
        return _records(payload, required)  # 沒有資料回空串列；有資料卻找不到表格時拋錯
    return rows


def _quote(
    code: str, name: str, o: Any, h: Any, lo: Any, c: Any, change: float | None, **rest: Any
) -> Quote | None:
    close = parse_number(c)
    if close is None or close <= 0:  # 當天沒有成交
        return None
    ref = None if change is None else round(close - change, 4)
    return Quote(
        code=code,
        name=name.strip(),
        open=parse_number(o),
        high=parse_number(h),
        low=parse_number(lo),
        close=close,
        ref_price=ref if ref and ref > 0 else None,
        **rest,
    )


# ---------- 證交所 ----------


def _twse_change(sign_cell: str, diff: str) -> float | None:
    """漲跌(+/-) 是 HTML（紅色 +、綠色 −、空白是平盤、X 是不比價）；漲跌價差不帶正負號。"""
    sign = _TAG.sub("", sign_cell or "").strip()
    amount = parse_number(diff)
    if sign == "X" or amount is None:
        return None
    if sign == "-":
        return -abs(amount)
    if sign == "+":
        return abs(amount)
    return 0.0 if amount == 0 else None


def parse_twse_quotes(payload: dict[str, Any]) -> list[Quote]:
    fields = (
        "證券代號",
        "證券名稱",
        "成交股數",
        "成交金額",
        "開盤價",
        "最高價",
        "最低價",
        "收盤價",
    )
    rows = _records(payload, (*fields, "漲跌(+/-)", "漲跌價差"))
    quotes = []
    for r in rows:
        code = r["證券代號"].strip()
        if not is_common_stock(code):
            continue
        q = _quote(
            code,
            r["證券名稱"],
            r["開盤價"],
            r["最高價"],
            r["最低價"],
            r["收盤價"],
            _twse_change(r["漲跌(+/-)"], r["漲跌價差"]),
            next_ref=None,
            volume=parse_number(r["成交股數"]) or 0.0,
            value=parse_number(r["成交金額"]) or 0.0,
        )
        if q:
            quotes.append(q)
    return quotes


def parse_twse_flows(payload: dict[str, Any]) -> list[Flow]:
    foreign = "外陸資{}股數(不含外資自營商)"
    fields = (
        "證券代號",
        "證券名稱",
        foreign.format("買進"),
        foreign.format("賣出"),
        foreign.format("買賣超"),
        "外資自營商買賣超股數",
        "投信買賣超股數",
        "自營商買賣超股數",
        "三大法人買賣超股數",
    )
    flows = []
    for r in _records(payload, fields):
        code = r["證券代號"].strip()
        if not is_common_stock(code):
            continue
        flows.append(
            Flow(
                code=code,
                name=r["證券名稱"].strip(),
                foreign_buy=_int(r[fields[2]]),
                foreign_sell=_int(r[fields[3]]),
                foreign_net=_int(r[fields[4]]),
                foreign_dealer_net=_int(r[fields[5]]),
                trust_net=_int(r[fields[6]]),
                dealer_net=_int(r[fields[7]]),
                total_net=_int(r[fields[8]]),
            )
        )
    return flows


def parse_twse_holdings(payload: dict[str, Any]) -> list[Holding]:
    fields = (
        "證券代號",
        "證券名稱",
        "發行股數",
        "全體外資及陸資持有股數",
        "全體外資及陸資持股比率",
        "外資及陸資共用法令投資上限比率",
    )
    holdings = []
    for r in _records(payload, fields):
        code = r["證券代號"].strip()
        ratio = _ratio(r[fields[4]])
        if not is_common_stock(code) or ratio is None:
            continue
        holdings.append(
            Holding(
                code=code,
                name=r["證券名稱"].strip(),
                shares_issued=_int(r[fields[2]]),
                foreign_shares=_int(r[fields[3]]),
                foreign_ratio=ratio,
                limit_ratio=_ratio(r[fields[5]]),
            )
        )
    return holdings


# ---------- 櫃買中心 ----------


def parse_tpex_quotes(payload: dict[str, Any]) -> list[Quote]:
    """漲跌是「+0.95」「-0.30」「0.00」；除權息當天寫「除息」「除權」，參考價留空。"""
    fields = ("代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "成交股數", "成交金額(元)")
    rows = _all_records(payload, (*fields, "次日參考價"))
    quotes = []
    for r in rows:
        code = r["代號"].strip()
        if not is_common_stock(code):
            continue
        q = _quote(
            code,
            r["名稱"],
            r["開盤"],
            r["最高"],
            r["最低"],
            r["收盤"],
            parse_number(r["漲跌"]),
            next_ref=parse_number(r["次日參考價"]),
            volume=parse_number(r["成交股數"]) or 0.0,
            value=parse_number(r["成交金額(元)"]) or 0.0,
        )
        if q:
            quotes.append(q)
    return quotes


# 櫃買中心三大法人表的欄位：代號、名稱，7 組「買進、賣出、買賣超」，最後是合計。7 組依序是
# 外資及陸資（不含外資自營商）、外資自營商、外資及陸資合計、投信、自營商（自行買賣）、
# 自營商（避險）、自營商合計（2026-12 依網頁表頭與加總核對）。
_TPEX_FLOW_FIELDS = ["代號", "名稱", *(["買進股數", "賣出股數", "買賣超股數"] * 7)]
_TPEX_FLOW_TOTAL = "三大法人買賣超股數合計"


def parse_tpex_flows(payload: dict[str, Any]) -> list[Flow]:
    tables = payload.get("tables") or [payload]
    table = next((t for t in tables if t.get("fields")), None)
    if table is None or not table.get("data"):
        return []
    fields = [_norm(f) for f in table["fields"]]
    if fields != [*_TPEX_FLOW_FIELDS, _TPEX_FLOW_TOTAL]:
        raise FormatError(f"櫃買中心三大法人表的欄位和預期不同：{fields}")
    flows = []
    for row in table["data"]:
        code = str(row[0]).strip()
        if not is_common_stock(code):
            continue
        n = [_int(v) for v in row[2:]]
        groups = [n[i : i + 3] for i in range(0, 21, 3)]
        foreign, foreign_dealer, foreign_all, trust, dealer_self, dealer_hedge, dealer = groups
        total = n[21]
        if (
            foreign_all[2] != foreign[2] + foreign_dealer[2]
            or dealer[2] != dealer_self[2] + dealer_hedge[2]
            or total != foreign_all[2] + trust[2] + dealer[2]
        ):
            raise FormatError(f"櫃買中心三大法人表 {code} 的加總對不上，欄位順序可能改了：{row}")
        flows.append(
            Flow(
                code=code,
                name=str(row[1]).strip(),
                foreign_buy=foreign[0],
                foreign_sell=foreign[1],
                foreign_net=foreign[2],
                foreign_dealer_net=foreign_dealer[2],
                trust_net=trust[2],
                dealer_net=dealer[2],
                total_net=total,
            )
        )
    return flows


def parse_tpex_holdings(payload: dict[str, Any]) -> list[Holding]:
    fields = (
        "代號",
        "名稱",
        "發行股數(A)",
        "僑外資及陸資持有股數(C)",
        "僑外資及陸資持股比率(E=C/A)",
        "法令投資上限比率(F)",
    )
    holdings = []
    for r in _records(payload, fields):
        code = r["代號"].strip()
        ratio = _ratio(r[fields[4]])
        if not is_common_stock(code) or ratio is None:
            continue
        holdings.append(
            Holding(
                code=code,
                name=r["名稱"].strip(),
                shares_issued=_int(r[fields[2]]),
                foreign_shares=_int(r[fields[3]]),
                foreign_ratio=ratio,
                limit_ratio=_ratio(r[fields[5]]),
            )
        )
    return holdings


# ---------- 下載 ----------


class TwseChipSource:
    market = TWSE

    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(TWSE_MIN_INTERVAL)

    def quotes(self, day: date) -> list[Quote]:
        payload = self.http.get_json(
            f"{TWSE_BASE}/afterTrading/MI_INDEX",
            {"date": _ymd(day), "type": "ALLBUT0999", "response": "json"},
        )
        return parse_twse_quotes(payload)

    def flows(self, day: date) -> list[Flow]:
        payload = self.http.get_json(
            f"{TWSE_BASE}/fund/T86",
            {"date": _ymd(day), "selectType": "ALLBUT0999", "response": "json"},
        )
        return parse_twse_flows(payload)

    def holdings(self, day: date) -> list[Holding]:
        payload = self.http.get_json(
            f"{TWSE_BASE}/fund/MI_QFIIS",
            {"date": _ymd(day), "selectType": "ALLBUT0999", "response": "json"},
        )
        return parse_twse_holdings(payload)


class TpexChipSource:
    market = TPEX

    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(TPEX_MIN_INTERVAL)

    def quotes(self, day: date) -> list[Quote]:
        payload = self.http.get_json(
            f"{TPEX_BASE}/afterTrading/dailyQuotes",
            {"date": _slash(day), "type": "EW", "response": "json"},
        )
        return parse_tpex_quotes(payload)

    def flows(self, day: date) -> list[Flow]:
        payload = self.http.get_json(
            f"{TPEX_BASE}/insti/dailyTrade",
            {"type": "Daily", "sect": "EW", "date": _slash(day), "response": "json"},
        )
        return parse_tpex_flows(payload)

    def holdings(self, day: date) -> list[Holding]:
        payload = self.http.get_json(
            f"{TPEX_BASE}/insti/qfii", {"date": _slash(day), "response": "json"}
        )
        return parse_tpex_holdings(payload)
