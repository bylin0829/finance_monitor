"""證交所（上市）與櫃買中心（上櫃）的行情與除權息資料：下載與解析。

用哪個介面（2026-12 實測）：
- 上市個股：每日全市場收盤行情 MI_INDEX，一天一個請求涵蓋所有上市股。
- 上櫃個股：個股月成交資訊。櫃買中心的全市場日行情含權證、每天 1 MB 以上又慢，
  股票池裡的上櫃股只有少數幾檔，逐檔按月抓比較快。成交量單位是千股。
- 指數：加權指數與櫃買指數的月歷史（含開高低收），順便當作交易日曆。
- 價格基準變動：除權除息計算結果表、減資恢復買賣參考價（兩個市場各一份），以及證交所的
  變更面額恢復買賣參考價。櫃買中心的變更面額沒有找到對應的查詢介面，目前靠
  tw_prices 的「還原後單日漲跌過大」警告發現。

欄位一律依欄位名稱取值，不依位置：兩個交易所都改過欄位順序與內容（例如 2023 年的
MI_INDEX 漲跌價差不帶正負號）。欄位名稱裡的空白會先去掉（例：「日 期」）。
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any

from finance_monitor.ingest.http import ThrottledClient

TWSE_BASE = "https://www.twse.com.tw/rwd/zh"
TPEX_BASE = "https://www.tpex.org.tw/www/zh-tw"

# 證交所約每 5 秒超過 3 個請求就可能暫時封鎖 IP
TWSE_MIN_INTERVAL = 3.0
TPEX_MIN_INTERVAL = 1.0
ROC_OFFSET = 1911


class FormatError(ValueError):
    """回應格式和預期不同（交易所改版），需要修改解析程式。"""


@dataclass(frozen=True)
class DailyBar:
    code: str
    date: date
    open: float | None
    high: float | None
    low: float | None
    close: float
    volume: float | None
    # 來源已提供還原價時填入（例：Yahoo 的 ADR）；台股的 adj_close 由 price_adjustments 計算
    adj_close: float | None = None


@dataclass(frozen=True)
class Adjustment:
    """ex_date 起價格基準由 prev_close 變成 ref_price。"""

    code: str
    ex_date: date
    kind: str  # ex_rights / capital_reduction
    prev_close: float
    ref_price: float
    source: str


# ---------- 解析工具 ----------


def parse_tw_date(text: str) -> date:
    """解析交易所常見的日期寫法：民國或西元，斜線、年月日或連寫。

    例：114/07/01、114年12月11日、1120213（民國連寫）、2023/01/03、20230103。
    """
    s = text.strip()
    if m := re.fullmatch(r"(\d{2,4})\s*[/年-]\s*(\d{1,2})\s*[/月-]\s*(\d{1,2})\s*日?", s):
        y, mo, d = (int(g) for g in m.groups())
    elif re.fullmatch(r"\d{7,8}", s):
        y, mo, d = int(s[:-4]), int(s[-4:-2]), int(s[-2:])
    else:
        raise FormatError(f"無法解析日期：{text!r}")
    if y < ROC_OFFSET:
        y += ROC_OFFSET
    return date(y, mo, d)


def parse_number(text: Any) -> float | None:
    """「1,445.00」→ 1445.0。沒有成交的「--」「---」、空字串或其他非數字回傳 None。"""
    if text is None:
        return None
    s = str(text).replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _norm(field: str) -> str:
    return re.sub(r"\s+", "", field)


def _records(payload: dict[str, Any], required: Iterable[str]) -> list[dict[str, str]]:
    """找出含有 required 欄位的表格，轉成「欄位名稱 → 值」的列。

    沒有資料（休市、查詢區間沒有事件）回傳空串列；回應說有資料卻找不到表格時拋 FormatError。
    """
    required = tuple(required)
    tables = payload.get("tables") or [payload]
    for table in tables:
        fields = [_norm(f) for f in table.get("fields") or []]
        if all(r in fields for r in required):
            return [dict(zip(fields, row, strict=False)) for row in table.get("data") or []]
    stat = str(payload.get("stat", "")).lower()
    if stat == "ok" and any(t.get("data") for t in tables):
        raise FormatError(f"找不到含有欄位 {required} 的表格")
    return []


def _bar(
    code: str, day: date, o: Any, h: Any, lo: Any, c: Any, vol: float | None
) -> DailyBar | None:
    close = parse_number(c)
    if close is None or close <= 0:  # 當天沒有成交
        return None
    return DailyBar(code, day, parse_number(o), parse_number(h), parse_number(lo), close, vol)


# ---------- 解析：證交所 ----------


def parse_twse_daily(payload: dict[str, Any], day: date) -> list[DailyBar]:
    rows = _records(payload, ("證券代號", "開盤價", "最高價", "最低價", "收盤價", "成交股數"))
    bars = []
    for r in rows:
        bar = _bar(
            r["證券代號"].strip(),
            day,
            r["開盤價"],
            r["最高價"],
            r["最低價"],
            r["收盤價"],
            parse_number(r["成交股數"]),
        )
        if bar:
            bars.append(bar)
    return bars


def parse_twse_index_month(payload: dict[str, Any], code: str) -> list[DailyBar]:
    rows = _records(payload, ("日期", "開盤指數", "最高指數", "最低指數", "收盤指數"))
    bars = []
    for r in rows:
        bar = _bar(
            code,
            parse_tw_date(r["日期"]),
            r["開盤指數"],
            r["最高指數"],
            r["最低指數"],
            r["收盤指數"],
            None,
        )
        if bar:
            bars.append(bar)
    return bars


def _adjustments(
    rows: list[dict[str, str]],
    *,
    date_field: str,
    code_field: str,
    prev_field: str,
    ref_field: str,
    kind: str,
    source: str,
) -> list[Adjustment]:
    result = []
    for r in rows:
        prev, ref = parse_number(r[prev_field]), parse_number(r[ref_field])
        if not prev or not ref or prev <= 0 or ref <= 0:
            continue
        result.append(
            Adjustment(r[code_field].strip(), parse_tw_date(r[date_field]), kind, prev, ref, source)
        )
    return result


def parse_twse_ex_rights(payload: dict[str, Any]) -> list[Adjustment]:
    fields = ("資料日期", "股票代號", "除權息前收盤價", "除權息參考價")
    return _adjustments(
        _records(payload, fields),
        date_field=fields[0],
        code_field=fields[1],
        prev_field=fields[2],
        ref_field=fields[3],
        kind="ex_rights",
        source="TWSE TWT49U",
    )


def _parse_twse_resumption(payload: dict[str, Any], kind: str, source: str) -> list[Adjustment]:
    """減資與變更面額都是「停止買賣 → 恢復買賣」，表格欄位相同。"""
    fields = ("恢復買賣日期", "股票代號", "停止買賣前收盤價格", "恢復買賣參考價")
    return _adjustments(
        _records(payload, fields),
        date_field=fields[0],
        code_field=fields[1],
        prev_field=fields[2],
        ref_field=fields[3],
        kind=kind,
        source=source,
    )


def parse_twse_capital_reduction(payload: dict[str, Any]) -> list[Adjustment]:
    return _parse_twse_resumption(payload, "capital_reduction", "TWSE TWTAUU")


def parse_twse_par_value_change(payload: dict[str, Any]) -> list[Adjustment]:
    return _parse_twse_resumption(payload, "par_value_change", "TWSE TWTB8U")


# ---------- 解析：櫃買中心 ----------


def parse_tpex_stock_month(payload: dict[str, Any], code: str) -> list[DailyBar]:
    """成交量欄位舊資料叫「成交仟股」、新資料叫「成交張數」，單位都是 1,000 股。"""
    rows = _records(payload, ("日期", "開盤", "最高", "最低", "收盤"))
    bars = []
    for r in rows:
        thousand_shares = parse_number(r.get("成交張數", r.get("成交仟股")))
        bar = _bar(
            code,
            parse_tw_date(r["日期"]),
            r["開盤"],
            r["最高"],
            r["最低"],
            r["收盤"],
            None if thousand_shares is None else thousand_shares * 1000,
        )
        if bar:
            bars.append(bar)
    return bars


def parse_tpex_index_month(payload: dict[str, Any], code: str) -> list[DailyBar]:
    rows = _records(payload, ("日期", "開市", "最高", "最低", "收市"))
    bars = []
    for r in rows:
        bar = _bar(code, parse_tw_date(r["日期"]), r["開市"], r["最高"], r["最低"], r["收市"], None)
        if bar:
            bars.append(bar)
    return bars


def parse_tpex_ex_rights(payload: dict[str, Any]) -> list[Adjustment]:
    fields = ("除權息日期", "代號", "除權息前收盤價", "除權息參考價")
    return _adjustments(
        _records(payload, fields),
        date_field=fields[0],
        code_field=fields[1],
        prev_field=fields[2],
        ref_field=fields[3],
        kind="ex_rights",
        source="TPEx exDailyQ",
    )


def parse_tpex_capital_reduction(payload: dict[str, Any]) -> list[Adjustment]:
    fields = ("恢復買賣日期", "股票代號", "最後交易日之收盤價格", "減資恢復買賣開始日參考價格")
    return _adjustments(
        _records(payload, fields),
        date_field=fields[0],
        code_field=fields[1],
        prev_field=fields[2],
        ref_field=fields[3],
        kind="capital_reduction",
        source="TPEx revivt",
    )


# ---------- 下載 ----------


def _ymd(d: date) -> str:
    return d.strftime("%Y%m%d")


def _slash(d: date) -> str:
    return d.strftime("%Y/%m/%d")


class TwseSource:
    INDEX_CODE = "TAIEX"

    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(TWSE_MIN_INTERVAL)

    def daily_quotes(self, day: date) -> list[DailyBar]:
        """當天全部上市股的收盤行情；休市回傳空串列。"""
        payload = self.http.get_json(
            f"{TWSE_BASE}/afterTrading/MI_INDEX",
            {"date": _ymd(day), "type": "ALLBUT0999", "response": "json"},
        )
        return parse_twse_daily(payload, day)

    def index_month(self, month: date) -> list[DailyBar]:
        payload = self.http.get_json(
            f"{TWSE_BASE}/TAIEX/MI_5MINS_HIST",
            {"date": _ymd(month.replace(day=1)), "response": "json"},
        )
        return parse_twse_index_month(payload, self.INDEX_CODE)

    def adjustments(self, start: date, end: date) -> list[Adjustment]:
        params = {"startDate": _ymd(start), "endDate": _ymd(end), "response": "json"}
        ex = self.http.get_json(f"{TWSE_BASE}/exRight/TWT49U", params)
        reduction = self.http.get_json(f"{TWSE_BASE}/reducation/TWTAUU", params)
        par_value = self.http.get_json(f"{TWSE_BASE}/change/TWTB8U", params)
        return (
            parse_twse_ex_rights(ex)
            + parse_twse_capital_reduction(reduction)
            + parse_twse_par_value_change(par_value)
        )


class TpexSource:
    INDEX_CODE = "TPEX"

    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(TPEX_MIN_INTERVAL)

    def stock_month(self, code: str, month: date) -> list[DailyBar]:
        payload = self.http.get_json(
            f"{TPEX_BASE}/afterTrading/tradingStock",
            {"code": code, "date": _slash(month.replace(day=1)), "response": "json"},
        )
        return parse_tpex_stock_month(payload, code)

    def index_month(self, month: date) -> list[DailyBar]:
        payload = self.http.get_json(
            f"{TPEX_BASE}/indexInfo/inx",
            {"date": _slash(month.replace(day=1)), "response": "json"},
        )
        return parse_tpex_index_month(payload, self.INDEX_CODE)

    def adjustments(self, start: date, end: date) -> list[Adjustment]:
        params = {"startDate": _slash(start), "endDate": _slash(end), "response": "json"}
        ex = self.http.get_json(f"{TPEX_BASE}/bulletin/exDailyQ", params)
        reduction = self.http.get_json(f"{TPEX_BASE}/bulletin/revivt", params)
        return parse_tpex_ex_rights(ex) + parse_tpex_capital_reduction(reduction)
