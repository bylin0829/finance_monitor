"""股票池與台股指數：版控裡的 seeds/tw_universe.csv 是唯一來源，同步到 assets 表。

股票池的變動要經過 git 才會生效（spec「已決定事項」2026-12-02）。CSV 由
scripts/build_tw_universe.py 產生，之後可以手動修改。
"""

import csv
import logging
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.config import ROOT
from finance_monitor.db.models import ASSET_TYPES, Asset

log = logging.getLogger(__name__)

UNIVERSE_CSV = ROOT / "seeds" / "tw_universe.csv"
ASSET_COLUMNS = ("id", "asset_type", "code", "name", "market", "timezone")
TW_MARKETS = ("TWSE", "TPEx")


@dataclass(frozen=True)
class SyncResult:
    added: list[str]
    updated: list[str]
    not_in_csv: list[str]


def read_universe(path: Path = UNIVERSE_CSV) -> list[dict[str, str]]:
    """讀取並檢查 CSV。note 欄只給人看，不寫入資料庫。"""
    with path.open(encoding="utf-8", newline="") as f:
        rows = [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]
    seen: set[str] = set()
    for i, row in enumerate(rows, start=2):
        missing = [c for c in ASSET_COLUMNS if not row.get(c)]
        if missing:
            raise ValueError(f"{path.name} 第 {i} 行缺少欄位：{missing}")
        if row["asset_type"] not in ASSET_TYPES:
            raise ValueError(f"{path.name} 第 {i} 行 asset_type 不合法：{row['asset_type']}")
        if row["market"] not in TW_MARKETS:
            raise ValueError(f"{path.name} 第 {i} 行 market 必須是 {TW_MARKETS}：{row['market']}")
        ZoneInfo(row["timezone"])  # 時區名稱錯誤時直接報錯
        if row["id"] in seen:
            raise ValueError(f"{path.name} 第 {i} 行 id 重複：{row['id']}")
        seen.add(row["id"])
    return rows


def sync_assets(session: Session, rows: list[dict[str, str]]) -> SyncResult:
    """新增或更新 CSV 裡的標的。

    CSV 沒有、資料庫有的台股標的只回報，不刪除（行情與判斷仍引用它）。
    """
    existing = {a.id: a for a in session.scalars(select(Asset))}
    added, updated = [], []
    for row in rows:
        values = {c: row[c] for c in ASSET_COLUMNS}
        current = existing.get(row["id"])
        if current is None:
            added.append(row["id"])
        elif any(getattr(current, c) != values[c] for c in ASSET_COLUMNS):
            updated.append(row["id"])
        stmt = insert(Asset).values(**values)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["id"],
                set_={c: stmt.excluded[c] for c in ASSET_COLUMNS if c != "id"},
            )
        )
    csv_ids = {r["id"] for r in rows}
    not_in_csv = sorted(
        a.id for a in existing.values() if a.market in TW_MARKETS and a.id not in csv_ids
    )
    if not_in_csv:
        log.warning("資料庫有、CSV 沒有的台股標的（保留不刪）：%s", ", ".join(not_in_csv))
    return SyncResult(added, updated, not_in_csv)
