"""異常報酬（spec「驗證方法」）：AR_{s,t} = R_{s,t} − β_s × R_{m,t}。

- R：還原價的日報酬（前一個台股交易日收盤到 t 收盤），停牌日不計。
- R_m：上市個股用加權指數，上櫃個股用櫃買指數。
- β：t 之前 BETA_WINDOW 個台股交易日（不含 t）的單變量迴歸，有效樣本少於 BETA_MIN_OBS 天的
  日子沒有 AR。每天各自估，所以 AR_t 只用到 t 以前的資料，回測與基準係數共用同一個算法。
"""

from finance_monitor.exposures import regress
from finance_monitor.ingest.tw_prices import INDEX_ASSET_IDS, TWSE

BETA_WINDOW = 120
BETA_MIN_OBS = 100


def market_index_id(market: str | None) -> str:
    """個股對應的大盤指數：上櫃用櫃買指數，其餘用加權指數。"""
    return INDEX_ASSET_IDS.get(market or TWSE, INDEX_ASSET_IDS[TWSE])


def abnormal_returns(stock: list[float | None], market: list[float | None]) -> list[float | None]:
    """和 stock、market（都對齊到台股交易日）等長的 AR；資料不足的日子是 None。"""
    result: list[float | None] = [None] * len(stock)
    for t in range(BETA_WINDOW, len(stock)):
        if stock[t] is None or market[t] is None:
            continue
        pairs = [
            (m, s)
            for s, m in zip(stock[t - BETA_WINDOW : t], market[t - BETA_WINDOW : t], strict=True)
            if s is not None and m is not None
        ]
        if len(pairs) < BETA_MIN_OBS:
            continue
        est = regress([m for m, _ in pairs], [s for _, s in pairs])
        if est is None:
            continue
        result[t] = stock[t] - est.beta * market[t]
    return result
