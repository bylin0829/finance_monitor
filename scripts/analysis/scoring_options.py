"""計分選項比較（docs/analysis/2026-12-05-scoring-options.md 的表格）。

    uv run python scripts/analysis/scoring_options.py eval/backtest/<執行時間>_backfill/samples.csv

讀回測的 samples.csv（現行圖譜），比較「只用某些路徑、某些事件」時的判斷力。samples.csv 要是
因子路徑有計分時跑出來的（impacts.FACTOR_WEIGHT = 0.5），否則裡面沒有因子路徑的樣本。
第一次執行會把樣本載入 data/analysis_samples.db（約 1 分鐘），之後重跑直接用；換了
samples.csv 要加 --rebuild。

統計單位和回測相同：個股 × 反應日一筆，分數是選到的路徑加總，方向取正負號，不含盤中。
- lift：命中率 − 隨機基準（同樣的看多／看空比例、和實際漲跌隨機配對的期望命中率）。
- 逐日 lift：每天各自算 lift 再對天數平均，括號是對天數的 t 值（同一天的個股高度相關，
  用天數當樣本數才不會高估顯著性）。
- IC：每天個股的分數和異常報酬的等級相關，對天數平均，括號是 t 值。
- 多空價差：每天「看多的平均異常報酬 − 看空的平均異常報酬」，對天數平均（基點），不受
  看空比例影響。
校正期／驗證期是回測的前 70%／後 30%；選項只能依校正期挑，驗證期用來確認。
"""

import argparse
import csv
import math
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRATCH_DB = ROOT / "data" / "analysis_samples.db"
MAIN_DB = ROOT / "data" / "finance_monitor.db"
GRAPH = "s.grp not like 'factor:%'"
FACTOR = "s.grp like 'factor:%'"
RELATIONS = ("self", "supplier", "customer", "competitor", "price_peer", "industry", "theme")
FACTORS = ("RISK", "OIL", "US_RATE", "USD", "CHINA", "SEMI", "US_TECH", "TWD")
EVENT_TYPES = ("EARN", "ORDER", "CAPEX", "TRADE", "GEO", "MACRO", "COMM", "REG", "SUPPLY")
MIN_STOCKS = 5  # 一天至少這麼多檔才算逐日統計

Row = tuple[str, str, float, float, str]  # (反應日, 標的, 淨分數, 1 日異常報酬, 期間)


def build(samples: Path) -> None:
    """samples.csv 的現行圖譜、各路徑組的樣本（不含 total）→ data/analysis_samples.db。"""
    db = sqlite3.connect(SCRATCH_DB)
    db.executescript(
        """
        drop table if exists s;
        drop table if exists ev;
        create table s(event_id int, etype text, day text, asset text, grp text, value real,
                       car1 real, period text, intraday int);
        create table ev(event_id int primary key, novelty real, cred text, surprise real);
        """
    )

    def rows():
        with samples.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["graph"] != "current":
                    break
                if r["group"] == "total" or not r["car1"]:
                    continue
                yield (
                    int(r["event_id"]), r["event_type"], r["day"], r["asset_id"], r["group"],
                    float(r["value"]), float(r["car1"]), r["period"][:3],
                    int(r["bucket"] == "intraday"),
                )  # fmt: skip

    db.executemany("insert into s values (?,?,?,?,?,?,?,?,?)", rows())
    main = sqlite3.connect(MAIN_DB)
    db.executemany(
        "insert into ev values (?,?,?,?)",
        main.execute("select id, novelty, credibility, surprise from events"),
    )
    db.executescript("create index s_day on s(day, asset); create index s_grp on s(grp);")
    db.commit()


def fetch(db: sqlite3.Connection, where: str = "1") -> list[Row]:
    query = f"""
        select s.day, s.asset, sum(s.value), max(s.car1), min(s.period)
        from s join ev on ev.event_id = s.event_id
        where s.intraday = 0 and {where}
        group by s.day, s.asset
    """
    return [r for r in db.execute(query) if r[2] and abs(r[2]) > 1e-10]


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2
        i = j + 1
    return ranks


def _corr(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if not sxx or not syy:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / math.sqrt(sxx * syy)


def _lift(rows: list[Row]) -> float:
    n = len(rows)
    hit = sum(r[2] * r[3] > 0 for r in rows) / n
    long = sum(r[2] > 0 for r in rows) / n
    up = sum(r[3] > 0 for r in rows) / n
    down = sum(r[3] < 0 for r in rows) / n
    return hit - (long * up + (1 - long) * down)


def _mean_t(values: list[float]) -> str:
    if len(values) < 3 or not statistics.stdev(values):
        return "—"
    mean = statistics.mean(values)
    t = mean / (statistics.stdev(values) / math.sqrt(len(values)))
    return f"{mean:+.3f}（t {t:+.1f}）"


def _spread(by_day: dict[str, list[Row]]) -> str:
    daily = []
    for rows in by_day.values():
        longs = [r[3] for r in rows if r[2] > 0]
        shorts = [r[3] for r in rows if r[2] < 0]
        if len(longs) >= 3 and len(shorts) >= 3:
            daily.append((statistics.mean(longs) - statistics.mean(shorts)) * 1e4)
    if len(daily) < 3:
        return "—"
    t = statistics.mean(daily) / (statistics.stdev(daily) / math.sqrt(len(daily)))
    return f"{statistics.mean(daily):+.1f}（t {t:+.1f}）"


def summarize(rows: list[Row], period: str, top: float | None = None) -> list[str]:
    """一個期間的 [樣本, 天數, 看多比例, 命中率, lift, 逐日 lift, IC, 多空價差]。
    top：每天只留 |淨分數| 最大的前 top 比例。"""
    by_day: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        if r[4] == period:
            by_day[r[0]].append(r)
    if top:
        for day, day_rows in by_day.items():
            keep = max(1, int(len(day_rows) * top))
            by_day[day] = sorted(day_rows, key=lambda r: -abs(r[2]))[:keep]
    kept = [r for day_rows in by_day.values() for r in day_rows]
    if len(kept) < 30:
        return ["—"] * 8
    n = len(kept)
    ics = [
        ic
        for day_rows in by_day.values()
        if len(day_rows) >= 2 * MIN_STOCKS
        and (ic := _corr(_ranks([r[2] for r in day_rows]), _ranks([r[3] for r in day_rows])))
        is not None
    ]
    lifts = [_lift(day_rows) for day_rows in by_day.values() if len(day_rows) >= MIN_STOCKS]
    return [
        str(n),
        str(len(by_day)),
        f"{sum(r[2] > 0 for r in kept) / n:.0%}",
        f"{sum(r[2] * r[3] > 0 for r in kept) / n:.1%}",
        f"{_lift(kept) * 100:+.1f} pp",
        _mean_t(lifts),
        _mean_t(ics),
        _spread(by_day),
    ]


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("samples", type=Path, nargs="?", help="回測的 samples.csv")
    parser.add_argument("--rebuild", action="store_true", help="重新載入 samples.csv")
    args = parser.parse_args()
    if args.rebuild or not SCRATCH_DB.exists():
        if args.samples is None:
            parser.error("第一次執行要指定 samples.csv")
        build(args.samples)
    db = sqlite3.connect(SCRATCH_DB)

    options: list[tuple[str, str, float | None]] = [
        ("原本的計分（全部路徑）", "1", None),
        ("原本的計分，每天 |分數| 前 20%", "1", 0.2),
        ("只用圖譜路徑", GRAPH, None),
        ("只用圖譜路徑，每天 |分數| 前 20%", GRAPH, 0.2),
        ("只用因子路徑", FACTOR, None),
        ("圖譜路徑，不含主題", f"{GRAPH} and s.grp != 'theme'", None),
    ]
    options += [(f"只有 {g}", f"s.grp = '{g}'", None) for g in RELATIONS]
    options += [(f"只有 factor:{f}", f"s.grp = 'factor:{f}'", None) for f in FACTORS]
    options += [
        ("圖譜路徑，首發（新穎度 ≥ 0.8）", f"{GRAPH} and ev.novelty >= 0.8", None),
        ("圖譜路徑，後續報導（新穎度 < 0.8）", f"{GRAPH} and ev.novelty < 0.8", None),
        ("圖譜路徑，可信度 B", f"{GRAPH} and ev.cred = 'B'", None),
        ("圖譜路徑，可信度 C", f"{GRAPH} and ev.cred = 'C'", None),
    ]
    options += [(f"圖譜路徑，{t}", f"{GRAPH} and s.etype = '{t}'", None) for t in EVENT_TYPES]

    header = "| 選項 | 樣本 | 天數 | 看多 | 命中率 | lift | 逐日 lift | IC | 多空價差（bp） |"
    results = [(name, fetch(db, where), top) for name, where, top in options]
    for period, title in (("cal", "校正期"), ("val", "驗證期")):
        print(f"\n### {title}\n\n{header}\n|{' --- |' * 9}")
        for name, rows, top in results:
            print(f"| {name} | " + " | ".join(summarize(rows, period, top)) + " |")


if __name__ == "__main__":
    main()
