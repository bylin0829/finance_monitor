"""產生 seeds/tw_universe.csv：0050 與 0051 成分股，加上 spec 國際大廠名單的起始候選台股。

    uv run python scripts/build_tw_universe.py

成分股取自 MoneyDJ 的 ETF 持股頁（每月更新，只有名稱），用證交所收盤行情對照代號；
不在上市名單的代號再到櫃買中心確認。產生後檢查 git diff，確認變動合理再 commit，
之後執行 `uv run finance-monitor universe-sync` 寫入資料庫。
"""

import csv
import re
import sys
from datetime import timedelta

import httpx

from finance_monitor.clock import taipei_today
from finance_monitor.ingest.http import ThrottledClient
from finance_monitor.ingest.tw_sources import TPEX_BASE, TWSE_BASE, TWSE_MIN_INTERVAL
from finance_monitor.universe import ASSET_COLUMNS, UNIVERSE_CSV

ETFS = ("0050", "0051")
MONEYDJ_HOLDINGS = "https://www.moneydj.com/ETF/X/Basic/Basic0007a.xdjhtm?etfid={etf}.TW"

# spec「第一版國際大廠名單」表格中的起始候選台股
SPEC_CANDIDATES = (
    "1476 1536 2303 2317 2324 2330 2344 2345 2356 2382 2408 2454 2603 2609 2615 2634 "
    "3008 3231 3665 3680 4938 5347 6196 6669 9904 9910"
).split()

INDICES = [
    {"id": "idx:TAIEX", "code": "TAIEX", "name": "發行量加權股價指數", "market": "TWSE"},
    {"id": "idx:TPEX", "code": "TPEX", "name": "櫃買指數", "market": "TPEx"},
]


def etf_holdings(etf: str) -> tuple[str, list[str]]:
    html = httpx.get(
        MONEYDJ_HOLDINGS.format(etf=etf), headers={"User-Agent": "Mozilla/5.0"}, timeout=30
    ).text
    table = html[html.index('id="Repeater1"') :]
    as_of = re.findall(r"資料日期：([\d/]+)", html[: html.index('id="Repeater1"')])[-1]
    names = re.findall(r'<td class="col05">([^<]+)</td>', table)
    if not names:
        raise RuntimeError(f"{etf} 持股頁找不到成分股，網頁可能改版")
    return as_of, [n.strip() for n in names]


def twse_listing() -> dict[str, str]:
    """最近一個交易日的上市股：代號 → 名稱。"""
    http = ThrottledClient(TWSE_MIN_INTERVAL)
    day = taipei_today()
    for _ in range(10):
        payload = http.get_json(
            f"{TWSE_BASE}/afterTrading/MI_INDEX",
            {"date": day.strftime("%Y%m%d"), "type": "ALLBUT0999", "response": "json"},
        )
        for table in payload.get("tables") or []:
            if "證券代號" in (table.get("fields") or []) and table.get("data"):
                return {r[0].strip(): r[1].strip() for r in table["data"]}
        day -= timedelta(days=1)
    raise RuntimeError("最近 10 天都找不到證交所收盤行情")


def tpex_name(code: str) -> str | None:
    http = ThrottledClient(1.0)
    month = taipei_today().replace(day=1)
    for _ in range(3):
        payload = http.get_json(
            f"{TPEX_BASE}/afterTrading/tradingStock",
            {"code": code, "date": month.strftime("%Y/%m/%d"), "response": "json"},
        )
        if payload.get("name") and payload["tables"][0].get("data"):
            return payload["name"].strip()
        month = (month - timedelta(days=1)).replace(day=1)
    return None


def main() -> int:
    listing = twse_listing()
    code_by_name = {name: code for code, name in listing.items()}
    notes: dict[str, list[str]] = {}
    markets: dict[str, str] = {}
    names: dict[str, str] = {}

    for etf in ETFS:
        as_of, holdings = etf_holdings(etf)
        print(f"{etf}：{len(holdings)} 檔（持股資料日期 {as_of}）")
        for name in holdings:
            code = code_by_name.get(name)
            if code is None:
                raise RuntimeError(f"{etf} 成分股「{name}」對不到上市代號，請手動補上")
            notes.setdefault(code, []).append(f"{etf}@{as_of}")
            markets[code], names[code] = "TWSE", name

    for code in SPEC_CANDIDATES:
        notes.setdefault(code, []).append("spec")
        if code in markets:
            continue
        if code in listing:
            markets[code], names[code] = "TWSE", listing[code]
            continue
        name = tpex_name(code)
        if name is None:
            raise RuntimeError(f"spec 候選 {code} 在上市與上櫃都找不到")
        markets[code], names[code] = "TPEx", name

    rows = [{**i, "asset_type": "index", "timezone": "Asia/Taipei", "note": ""} for i in INDICES]
    rows += [
        {
            "id": f"tw:{code}",
            "asset_type": "tw_stock",
            "code": code,
            "name": names[code],
            "market": markets[code],
            "timezone": "Asia/Taipei",
            "note": " ".join(notes[code]),
        }
        for code in sorted(markets)
    ]
    UNIVERSE_CSV.parent.mkdir(exist_ok=True)
    with UNIVERSE_CSV.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[*ASSET_COLUMNS, "note"], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    tpex = sorted(c for c, m in markets.items() if m == "TPEx")
    print(f"寫入 {UNIVERSE_CSV}：{len(markets)} 檔個股（上櫃 {len(tpex)} 檔：{', '.join(tpex)}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
