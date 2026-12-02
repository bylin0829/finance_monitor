"""因子代理指標與隔夜指標的來源：FRED、Yahoo Finance、中央銀行、上海航運交易所。

每個來源都提供 fetch(source_code, start, end) -> list[DailyBar]，bar.code 是 source_code。
各來源的日期都是該市場的當地日期（美股是美東日期），對齊台股時再依 assets.timezone 處理。

- FRED：fredgraph.csv 免金鑰，一個請求拿整段歷史。只有收盤值。
- Yahoo：非官方的 chart 介面，可能變動；給開高低收量與還原價（ADR 含股利）。
  盤中查詢時最後一根是還沒收盤的 bar，要丟掉。Stooq 已改成要瀏覽器驗證，不能用。
- 中證指數公司：滬深 300 的官方日線。Yahoo 的 000300.SS 日線歷史是空的（2026-12 實測）。
- 中央銀行：BP01D01 資料集是各幣別對美元的每日匯率（台北 16:00 銀行間即期），一次給 1993 年至今。
- 上海航運交易所：免費介面只有本週與上週的 SCFI；歷史要付費會員，所以從現在開始累積。
"""

import csv
import io
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from finance_monitor.ingest.http import ThrottledClient
from finance_monitor.ingest.tw_sources import DailyBar, FormatError, parse_number

FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
CBC_DATASET = "https://cpx.cbc.gov.tw/API/DataAPI/Get"
CBC_FX_FILE = "BP01D01"
SSE_INDEX = "https://en.sse.net.cn/currentIndex"
CSINDEX_PERF = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
SSE_SCFI_ITEM = "SCFI_T"  # 綜合指數


def _in_range(bars: list[DailyBar], start: date, end: date) -> list[DailyBar]:
    return [b for b in bars if start <= b.date <= end]


# ---------- FRED ----------


def parse_fred_csv(text: str, code: str) -> list[DailyBar]:
    """第一欄是日期（observation_date 或 DATE），第二欄是數值；缺值是空白或「.」。"""
    reader = csv.reader(io.StringIO(text.lstrip("﻿")))
    header = next(reader, None)
    if not header or len(header) < 2 or header[0] not in ("observation_date", "DATE"):
        raise FormatError(f"FRED {code} 的 CSV 格式不同：{header}")
    bars = []
    for row in reader:
        if len(row) < 2:
            continue
        value = parse_number(row[1])
        if value is None:
            continue
        bars.append(DailyBar(code, date.fromisoformat(row[0]), None, None, None, value, None))
    return bars


class FredSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        # FRED 對自訂 User-Agent 的 Python 請求不回應（2026-12 實測會逾時），用 httpx 預設值
        self.http = http or ThrottledClient(1.0, user_agent=None)

    def fetch(self, series: str, start: date, end: date) -> list[DailyBar]:
        text = self.http.get_text(
            FRED_CSV, {"id": series, "cosd": start.isoformat(), "coed": end.isoformat()}
        )
        return _in_range(parse_fred_csv(text, series), start, end)


# ---------- Yahoo ----------


def parse_yahoo_chart(payload: dict[str, Any], code: str, now: datetime) -> list[DailyBar]:
    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise FormatError(f"Yahoo {code}：{chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise FormatError(f"Yahoo {code}：沒有 result")
    result = results[0]
    meta = result.get("meta") or {}
    tz = ZoneInfo(meta.get("exchangeTimezoneName") or "UTC")
    timestamps = result.get("timestamp") or []
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    adj = (result.get("indicators", {}).get("adjclose") or [{}])[0].get("adjclose")

    # 交易時段還沒結束時，屬於這個時段的 bar 是盤中價，不是收盤價
    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    open_session_start = regular.get("start") if now.timestamp() < regular.get("end", 0) else None

    bars = []
    for i, ts in enumerate(timestamps):
        if open_session_start is not None and ts >= open_session_start:
            continue
        close = quote.get("close", [None] * len(timestamps))[i]
        if close is None:
            continue

        def at(field: str, i: int = i) -> float | None:
            values = quote.get(field)
            return values[i] if values else None

        bars.append(
            DailyBar(
                code,
                datetime.fromtimestamp(ts, tz).date(),
                at("open"),
                at("high"),
                at("low"),
                close,
                at("volume"),
                adj[i] if adj else None,
            )
        )
    return bars


class YahooSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0)

    def fetch(self, symbol: str, start: date, end: date) -> list[DailyBar]:
        period1 = int(datetime(start.year, start.month, start.day, tzinfo=UTC).timestamp())
        # 多抓一天，涵蓋美股在 UTC 隔天才結束的交易日
        period2 = int(datetime(end.year, end.month, end.day, tzinfo=UTC).timestamp()) + 2 * 86400
        payload = self.http.get_json(
            YAHOO_CHART.format(symbol=symbol),
            {"period1": str(period1), "period2": str(period2), "interval": "1d", "events": "div"},
        )
        return _in_range(parse_yahoo_chart(payload, symbol, datetime.now(UTC)), start, end)


# ---------- 中證指數公司 ----------


def parse_csindex_perf(payload: dict[str, Any], code: str) -> list[DailyBar]:
    """起始日不是交易日時，回應的第一列會標成起始日、內容卻是下一個交易日，要去掉。"""
    if str(payload.get("code")) != "200":
        raise FormatError(f"中證指數 {code}：{payload.get('msg')}")
    bars: list[DailyBar] = []
    for row in payload.get("data") or []:
        close = parse_number(row.get("close"))
        if close is None:
            continue
        day = str(row["tradeDate"])
        bar = DailyBar(
            code,
            date(int(day[:4]), int(day[4:6]), int(day[6:8])),
            parse_number(row.get("open")),
            parse_number(row.get("high")),
            parse_number(row.get("low")),
            close,
            parse_number(row.get("tradingVol")),
        )
        if bars and (bars[-1].open, bars[-1].high, bars[-1].low, bars[-1].close) == (
            bar.open, bar.high, bar.low, bar.close,
        ):  # fmt: skip
            bars.pop()
        bars.append(bar)
    return bars


class CsindexSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0)

    def fetch(self, index_code: str, start: date, end: date) -> list[DailyBar]:
        payload = self.http.get_json(
            CSINDEX_PERF,
            {
                "indexCode": index_code,
                "startDate": start.strftime("%Y%m%d"),
                "endDate": end.strftime("%Y%m%d"),
            },
        )
        return _in_range(parse_csindex_perf(payload, index_code), start, end)


# ---------- 中央銀行 ----------


def parse_cbc_fx(payload: dict[str, Any], column: str) -> list[DailyBar]:
    """dataSets 每列是 [日期, 各幣別...]；structure.Table1 依序列出幣別名稱。"""
    data = payload.get("data") or {}
    names = [
        str(c.get("data", "")).strip() for c in (data.get("structure") or {}).get("Table1", [])
    ]
    if column not in names:
        raise FormatError(f"央行匯率資料找不到欄位 {column!r}：{names}")
    index = names.index(column) + 1
    bars = []
    for row in data.get("dataSets") or []:
        value = parse_number(row[index]) if len(row) > index else None
        if value is None:
            continue
        day = row[0]
        bars.append(
            DailyBar(column, date(int(day[:4]), int(day[4:6]), int(day[6:8])), None, None, None,
                     value, None)
        )  # fmt: skip
    return bars


class CbcSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0)
        self._cache: dict[str, Any] | None = None

    def fetch(self, column: str, start: date, end: date) -> list[DailyBar]:
        if self._cache is None:  # 同一個資料集含所有幣別，一次執行只下載一次
            self._cache = self.http.get_json(CBC_DATASET, {"FileName": CBC_FX_FILE})
        return _in_range(parse_cbc_fx(self._cache, column), start, end)


# ---------- 上海航運交易所 ----------


def parse_sse_index(payload: dict[str, Any], code: str, item: str) -> list[DailyBar]:
    """回應只有本期（currentDate）與上期（lastDate）兩個值。"""
    if payload.get("status") != 1:
        raise FormatError(f"上海航運交易所 {code}：{payload.get('msg')}")
    data = payload.get("data") or {}
    line = next(
        (x for x in data.get("lineDataList") or [] if x.get("dataItemTypeName") == item), None
    )
    if line is None:
        raise FormatError(f"上海航運交易所 {code}：找不到 {item}")
    bars = []
    for date_key, value_key in (("lastDate", "lastContent"), ("currentDate", "currentContent")):
        value = parse_number(line.get(value_key))
        if data.get(date_key) and value is not None:
            day = date.fromisoformat(data[date_key])
            bars.append(DailyBar(code, day, None, None, None, value, None))
    return bars


class SseSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0)

    def fetch(self, index_name: str, start: date, end: date) -> list[DailyBar]:
        payload = self.http.get_json(SSE_INDEX, {"indexName": index_name})
        return _in_range(parse_sse_index(payload, index_name, SSE_SCFI_ITEM), start, end)
