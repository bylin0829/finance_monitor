"""因子路徑的兩個檢查（docs/analysis/2026-12-05-scoring-options.md）。

    uv run python scripts/analysis/factor_checks.py

因子路徑是「事件 → 因子的方向 → 個股的敏感度 ρ」兩段接起來的，這裡分開檢查：

1. 事件標的因子方向，和因子代理指標實際的變動一致嗎？看三個時段：新聞之前已經收盤的那一段、
   新聞之後第一個收盤的那一段（新聞當時還在走）、再下一段。只和「之前」一致，代表新聞是在
   描述已經發生的行情。
2. 假設完全知道因子當天的變動（上限），ρ × 變動能預測個股當天的方向嗎？ρ 分別對原始報酬
   （現行的因子敏感度）與異常報酬估計，只用 |t| ≥ 2、事件前已估好的版本（和回測相同）。

不用回測的 samples.csv，直接讀資料庫的事件與行情；都不呼叫 LLM。
"""

import math
import sys
from bisect import bisect_right
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from finance_monitor.backtest import load_market
from finance_monitor.clock import to_utc
from finance_monitor.db import get_engine
from finance_monitor.db.models import Article, Event, EventFactor
from finance_monitor.exposures import (
    LEVEL_DIFF,
    MIN_OBS,
    SETTLE_DAYS,
    T_MIN,
    US_SESSION,
    WINDOW,
    factor_changes,
    load_series,
    month_ends,
    regress,
)
from finance_monitor.factors import FACTORS, PROXY_SIGN

START, END = date(2024, 8, 1), date(2026, 6, 30)
# 代理指標的收盤時間；沒列的是美國時段（紐約 16:00）
CLOSES = {
    "TWD": (ZoneInfo("Asia/Taipei"), time(16, 0)),
    "CHINA": (ZoneInfo("Asia/Shanghai"), time(15, 0)),
}
NEW_YORK_CLOSE = (ZoneInfo("America/New_York"), time(16, 0))
DAILY = [(code, name, proxy) for code, name, proxy in FACTORS if code != "FREIGHT"]


def direction_vs_realized(session: Session, series: dict) -> None:
    print("## 1. 事件的因子方向 vs 因子實際的變動\n")
    print("| 因子 | 事件數 | 事件看漲比例 | 新聞之前那一段 | 新聞當時那一段 | 下一段 |")
    print("| --- | --- | --- | --- | --- | --- |")
    for code, name, proxy in DAILY:
        levels = series.get(proxy) or []
        if len(levels) < 100:
            continue
        zone, clock = CLOSES.get(code, NEW_YORK_CLOSE)
        closes = [datetime.combine(d, clock, zone).astimezone(UTC) for d, _ in levels]
        sign = PROXY_SIGN.get(code, 1)

        def change(i: int, levels=levels, sign=sign, code=code) -> float | None:
            if i <= 0 or i >= len(levels):
                return None
            prev, cur = levels[i - 1][1], levels[i][1]
            return sign * ((cur - prev) if code in LEVEL_DIFF else math.log(cur / prev))

        rows = session.execute(
            select(Article.first_seen_at, EventFactor.direction)
            .join(Event, Event.id == EventFactor.event_id)
            .join(Article, Article.id == Event.first_article_id)
            .where(
                EventFactor.factor_id == code,
                EventFactor.direction != 0,
                Article.ingest_mode == "backfill",
            )
        ).all()
        if not rows:
            continue
        counts: Counter = Counter()
        for seen, direction in rows:
            i = bisect_right(closes, to_utc(seen))  # 新聞之後第一個收盤
            for label, value in (
                ("before", change(i - 1)),
                ("at", change(i)),
                ("next", change(i + 1)),
            ):
                if value:
                    counts[label, "n"] += 1
                    counts[label, "hit"] += (value > 0) == (direction > 0)
        cells = [
            f"{counts[k, 'hit'] / max(counts[k, 'n'], 1):.0%}" for k in ("before", "at", "next")
        ]
        up = sum(d > 0 for _, d in rows) / len(rows)
        print(f"| {code} {name} | {len(rows)} | {up:.0%} | " + " | ".join(cells) + " |")


def oracle(market, series: dict) -> None:
    print("\n## 2. 完全知道因子當天的變動時，ρ × 變動的方向命中率（樣本外）\n")
    print("| 因子 | ρ 估計的對象 | 個股 × 日 | ρ > 0 的比例 | 對異常報酬 | 對原始報酬 |")
    print("| --- | --- | --- | --- | --- | --- |")
    dates = market.tw_dates
    versions = month_ends(dates, today=END + timedelta(days=60), history=WINDOW + 120)
    targets = (("原始報酬（現行）", market.stocks.returns), ("異常報酬", market.stocks.abnormal))
    for code, name, proxy in DAILY:
        if not series.get(proxy):
            continue
        changes = factor_changes(
            series[proxy],
            dates,
            lagged=code in US_SESSION,
            diff=code in LEVEL_DIFF,
            sign=PROXY_SIGN.get(code, 1),
        )
        for label, target in targets:
            rhos: dict[date, dict[str, float]] = {}
            for window_end in versions:
                end = bisect_right(dates, window_end)
                start = max(0, end - WINDOW)
                for asset_id, ys in target.items():
                    pairs = [
                        (x, y)
                        for x, y in zip(changes[start:end], ys[start:end], strict=True)
                        if x is not None and y is not None
                    ]
                    if len(pairs) < MIN_OBS:
                        continue
                    est = regress([p[0] for p in pairs], [p[1] for p in pairs])
                    if est and abs(est.t_stat) >= T_MIN:
                        rhos.setdefault(window_end, {})[asset_id] = est.rho
            counts: Counter = Counter()
            for t, day in enumerate(dates):
                usable = [w for w in versions if w < day - timedelta(days=SETTLE_DAYS)]
                if not (START <= day <= END) or not usable or not changes[t]:
                    continue
                for asset_id, rho in rhos.get(usable[-1], {}).items():
                    ar, raw = (
                        market.stocks.abnormal[asset_id][t],
                        market.stocks.returns[asset_id][t],
                    )
                    if ar is None or raw is None:
                        continue
                    counts["n"] += 1
                    counts["positive"] += rho > 0
                    counts["ar"] += rho * changes[t] * ar > 0
                    counts["raw"] += rho * changes[t] * raw > 0
            if n := counts["n"]:
                print(
                    f"| {code} {name} | {label} | {n} | {counts['positive'] / n:.0%} | "
                    f"{counts['ar'] / n:.1%} | {counts['raw'] / n:.1%} |"
                )


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    with Session(get_engine()) as session:
        series = load_series(session, [proxy for _, _, proxy in DAILY])
        direction_vs_realized(session, series)
        market = load_market(session)
    oracle(market, series)


if __name__ == "__main__":
    main()
