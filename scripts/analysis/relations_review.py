"""圖譜的邊依「被事件用到的次數」排序，決定先確認哪些（寫到 docs/analysis/relations-review.md）。

    uv run python scripts/analysis/relations_review.py

次數是資料庫裡以這條邊的起點當主角（主題邊是當主題）的事件數，回補與即時都算。邊的內容
直接讀 seeds/relations.csv；確認過的邊把 source_note 開頭的「待確認」拿掉、更新 verified_at，
再執行 `uv run finance-monitor graph-sync`。
"""

import csv
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "analysis" / "relations-review.md"
RELATION_NAMES = {
    "supplier": "供應商",
    "customer": "客戶",
    "competitor": "競爭者",
    "price_peer": "同業報價",
    "industry": "產業",
    "theme": "主題曝險",
}


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    db = sqlite3.connect(ROOT / "data" / "finance_monitor.db")
    counts = {
        (entity_id, role): n
        for entity_id, role, n in db.execute(
            "select entity_id, role, count(distinct event_id) from event_entities group by 1, 2"
        )
    }
    names = dict(db.execute("select id, name from entities"))
    with (ROOT / "seeds" / "relations.csv").open(newline="", encoding="utf-8") as f:
        edges = list(csv.DictReader(f))
    for e in edges:
        role = "theme" if e["relation_type"] == "theme" else "subject"
        e["events"] = counts.get((e["from_id"], role), 0)
    edges.sort(key=lambda e: (-e["events"], e["from_id"], e["to_id"]))
    pending = sum(e["source_note"].startswith("待確認") for e in edges)
    lines = [
        "# 圖譜的邊：確認順序",
        "",
        f"共 {len(edges)} 條邊，其中 {pending} 條還標「待確認」。依被事件用到的次數排序，"
        "次數多的邊對回測與判斷的影響最大，先確認。",
        "由 `scripts/analysis/relations_review.py` 產生。",
        "",
        "確認方式：對照年報、法說會或公司公告，改 `seeds/relations.csv`（拿掉 source_note 的"
        "「待確認」、更新 verified_at；關係不成立就刪掉那一列），再執行 "
        "`uv run finance-monitor graph-sync`。",
        "",
        "| 順序 | 起點 | 關係 | 台股 | 角色 | 用到的事件數 | 來源說明 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for i, e in enumerate(edges, 1):
        lines.append(
            f"| {i} | {names.get(e['from_id'], e['from_id'])} | "
            f"{RELATION_NAMES.get(e['relation_type'], e['relation_type'])} | {e['to_name']} | "
            f"{e['role']} | {e['events']} | {e['source_note']} |"
        )
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"{OUT.relative_to(ROOT)}：{len(edges)} 條邊，{pending} 條待確認")


if __name__ == "__main__":
    main()
