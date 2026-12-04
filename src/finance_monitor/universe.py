"""要追蹤的標的：版控裡的兩份 CSV 是唯一來源，同步到 assets 表。

- seeds/tw_universe.csv：台股股票池與台股指數。由 scripts/build_tw_universe.py 產生，可手動修改。
- seeds/intl_companies.csv：第一版的 30 家國際大廠，寫入 entities（type = company）。
- seeds/tw_aliases.csv：台股公司的英文名稱，寫入 entities.aliases，事件抽取比對候選實體用。
- seeds/agencies.csv：國家與機構（Fed、美國商務部等），寫入 entities（type = country／agency）。
- seeds/other_companies.csv：30 家大廠以外、新聞常出現的公司（OpenAI、SoftBank 等），寫入 entities
  （type = company）。只供事件抽取辨識主角；要產生台股影響，還要在 relations.csv 建邊。
- seeds/market_assets.csv：因子代理指標與隔夜指標（美債、匯率、油價、VIX、
  費半、滬深 300、SCFI、ADR），source／source_code 指定從哪裡抓。
- seeds/overnight_assets.csv：每天 08:45 隔夜快照要抓的報價（ingest/overnight.py）。已在
  market_assets.csv 的標的只填 id 與來源；只在快照出現的（台指期夜盤、那斯達克期貨）要填齊
  標的欄位，由 universe-sync 寫入 assets。列的順序就是頁首的顯示順序。

標的的變動要經過 git 才會生效（spec「已決定事項」2026-12-02）。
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
from finance_monitor.db.models import ASSET_TYPES, Asset, Entity

log = logging.getLogger(__name__)

UNIVERSE_CSV = ROOT / "seeds" / "tw_universe.csv"
MARKET_ASSETS_CSV = ROOT / "seeds" / "market_assets.csv"
COMPANIES_CSV = ROOT / "seeds" / "intl_companies.csv"
TW_ALIASES_CSV = ROOT / "seeds" / "tw_aliases.csv"
AGENCIES_CSV = ROOT / "seeds" / "agencies.csv"
OTHER_COMPANIES_CSV = ROOT / "seeds" / "other_companies.csv"
OVERNIGHT_ASSETS_CSV = ROOT / "seeds" / "overnight_assets.csv"
ASSET_COLUMNS = ("id", "asset_type", "code", "name", "market", "timezone")
TW_MARKETS = ("TWSE", "TPEx")
MARKET_SOURCES = ("fred", "yahoo", "csindex", "cbc", "sse")
OVERNIGHT_SOURCES = ("yahoo", "taifex")


@dataclass(frozen=True)
class SyncResult:
    added: list[str]
    updated: list[str]
    not_in_csv: list[str]


def _read_assets_csv(path: Path, required: tuple[str, ...]) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as f:
        rows = [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]
    seen: set[str] = set()
    for i, row in enumerate(rows, start=2):
        missing = [c for c in required if not row.get(c)]
        if missing:
            raise ValueError(f"{path.name} 第 {i} 行缺少欄位：{missing}")
        if row["asset_type"] not in ASSET_TYPES:
            raise ValueError(f"{path.name} 第 {i} 行 asset_type 不合法：{row['asset_type']}")
        ZoneInfo(row["timezone"])  # 時區名稱錯誤時直接報錯
        if row["id"] in seen:
            raise ValueError(f"{path.name} 第 {i} 行 id 重複：{row['id']}")
        seen.add(row["id"])
    return rows


def read_universe(path: Path = UNIVERSE_CSV) -> list[dict[str, str]]:
    """台股股票池與台股指數。note 欄只給人看，不寫入資料庫。"""
    rows = _read_assets_csv(path, ASSET_COLUMNS)
    for i, row in enumerate(rows, start=2):
        if row["market"] not in TW_MARKETS:
            raise ValueError(f"{path.name} 第 {i} 行 market 必須是 {TW_MARKETS}：{row['market']}")
    return rows


def read_market_assets(path: Path = MARKET_ASSETS_CSV) -> list[dict[str, str]]:
    """因子代理指標與隔夜指標。entity_id 可空白（例：ADR 的公司實體在建知識圖譜時才有）。"""
    rows = _read_assets_csv(path, (*ASSET_COLUMNS, "source", "source_code"))
    for i, row in enumerate(rows, start=2):
        if row["source"] not in MARKET_SOURCES:
            raise ValueError(
                f"{path.name} 第 {i} 行 source 必須是 {MARKET_SOURCES}：{row['source']}"
            )
        if row["market"] in TW_MARKETS:
            raise ValueError(f"{path.name} 第 {i} 行：台股行情由 tw_universe.csv 管理")
        tw_asset_id = row.get("tw_asset_id", "")
        if tw_asset_id and (row["asset_type"] != "adr" or not tw_asset_id.startswith("tw:")):
            raise ValueError(
                f"{path.name} 第 {i} 行：tw_asset_id 只用在 ADR，指向台股（tw:…）：{tw_asset_id}"
            )
    return rows


def read_overnight_assets(
    path: Path = OVERNIGHT_ASSETS_CSV, known: set[str] | None = None
) -> list[dict[str, str]]:
    """隔夜快照的報價清單。known 是其他 CSV 已定義的標的 id（預設讀 tw_universe 與
    market_assets）；不在裡面的列要填齊標的欄位，回傳時 new = "1"，由 universe-sync 寫入 assets。"""
    if known is None:
        known = {r["id"] for r in read_universe()} | {r["id"] for r in read_market_assets()}
    with path.open(encoding="utf-8", newline="") as f:
        rows = [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]
    seen: set[str] = set()
    for i, row in enumerate(rows, start=2):
        if not row.get("id") or not row.get("source") or not row.get("source_code"):
            raise ValueError(f"{path.name} 第 {i} 行缺少 id、source 或 source_code")
        if row["source"] not in OVERNIGHT_SOURCES:
            raise ValueError(
                f"{path.name} 第 {i} 行 source 必須是 {OVERNIGHT_SOURCES}：{row['source']}"
            )
        if row["id"] in seen:
            raise ValueError(f"{path.name} 第 {i} 行 id 重複：{row['id']}")
        seen.add(row["id"])
        row["new"] = "" if row["id"] in known else "1"
        if row["new"]:
            missing = [c for c in ASSET_COLUMNS if not row.get(c)]
            if missing:
                raise ValueError(f"{path.name} 第 {i} 行是新的標的，缺少欄位：{missing}")
            if row["asset_type"] not in ASSET_TYPES:
                raise ValueError(f"{path.name} 第 {i} 行 asset_type 不合法：{row['asset_type']}")
            ZoneInfo(row["timezone"])
    return rows


def adr_underlyings(rows: list[dict[str, str]] | None = None) -> dict[str, str]:
    """台股 asset_id → 它的 ADR asset_id（market_assets.csv 的 tw_asset_id 欄）。
    「照抄隔夜」基準用個股本身的 ADR 當迴歸變數；這個對應只在 CSV，不寫入 assets。"""
    rows = rows if rows is not None else read_market_assets()
    return {r["tw_asset_id"]: r["id"] for r in rows if r.get("tw_asset_id")}


def sync_assets(session: Session, rows: list[dict[str, str]]) -> SyncResult:
    """新增或更新 rows 裡的標的。rows 要包含所有 CSV，才能正確回報「資料庫有、CSV 沒有」。

    CSV 沒有、資料庫有的標的只回報，不刪除（行情與判斷仍引用它）。CSV 沒有 entity_id
    欄時不動資料庫裡的 entity_id（台股公司實體在建知識圖譜時才填）。
    """
    existing = {a.id: a for a in session.scalars(select(Asset))}
    added, updated = [], []
    for row in rows:
        columns = ASSET_COLUMNS + (("entity_id",) if "entity_id" in row else ())
        values = {c: row[c] or None for c in columns}
        current = existing.get(row["id"])
        if current is None:
            added.append(row["id"])
        elif any(getattr(current, c) != values[c] for c in columns):
            updated.append(row["id"])
        stmt = insert(Asset).values(**values)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["id"],
                set_={c: stmt.excluded[c] for c in columns if c != "id"},
            )
        )
    csv_ids = {r["id"] for r in rows}
    not_in_csv = sorted(a for a in existing if a not in csv_ids)
    if not_in_csv:
        log.warning("資料庫有、CSV 沒有的標的（保留不刪）：%s", ", ".join(not_in_csv))
    return SyncResult(added, updated, not_in_csv)


def tw_entity_id(code: str) -> str:
    """台股公司在 entities 的 id（例：TW2330）；知識圖譜的邊指向這個 id。"""
    return f"TW{code}"


def _split_aliases(text: str) -> list[str]:
    return [a.strip() for a in text.split("|") if a.strip()]


def read_tw_aliases(path: Path = TW_ALIASES_CSV) -> dict[str, list[str]]:
    """股票代號 → 英文名稱。開頭 = 的別名比對時區分大小寫（例：=UMC）。"""
    with path.open(encoding="utf-8", newline="") as f:
        rows = [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]
    result: dict[str, list[str]] = {}
    for i, row in enumerate(rows, start=2):
        if not row.get("code") or not row.get("aliases"):
            raise ValueError(f"{path.name} 第 {i} 行缺少 code 或 aliases")
        if row["code"] in result:
            raise ValueError(f"{path.name} 第 {i} 行代號重複：{row['code']}")
        result[row["code"]] = _split_aliases(row["aliases"])
    return result


def sync_tw_companies(
    session: Session,
    rows: list[dict[str, str]],
    aliases: dict[str, list[str]] | None = None,
) -> list[dict[str, str]]:
    """股票池的個股寫入 entities（type = company，tw_code = 股票代號）。名稱以 CSV 為準
    （去掉證交所標的 *）；有給 aliases（tw_aliases.csv）時別名也以它為準，沒列的個股別名為空。
    回傳加上 entity_id 的 rows，交給 sync_assets 寫入 assets.entity_id。"""
    unknown = sorted(
        set(aliases or {}) - {r["code"] for r in rows if r["asset_type"] == "tw_stock"}
    )
    if unknown:
        raise ValueError(f"tw_aliases.csv 有股票池沒有的代號：{', '.join(unknown)}")
    result = []
    for row in rows:
        if row["asset_type"] != "tw_stock":
            result.append(row)
            continue
        entity_id = tw_entity_id(row["code"])
        values = {"type": "company", "name": row["name"].replace("*", ""), "tw_code": row["code"]}
        if aliases is not None:
            values["aliases"] = aliases.get(row["code"], [])
        stmt = insert(Entity).values(id=entity_id, **{"aliases": [], **values})
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["id"], set_={k: stmt.excluded[k] for k in values}
            )
        )
        result.append({**row, "entity_id": entity_id})
    return result


@dataclass(frozen=True)
class Company:
    id: str
    name: str
    aliases: list[str]
    us_ticker: str | None
    cik: str | None  # 送 8-K 的公司才有；財報日歷史由 SEC EDGAR 取得


def read_companies(path: Path = COMPANIES_CSV) -> list[Company]:
    """國際大廠名單。id 與 seeds/news_feeds.csv 的 entity 欄一致。note 欄只給人看。"""
    with path.open(encoding="utf-8", newline="") as f:
        rows = [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]
    companies, seen = [], set()
    for i, row in enumerate(rows, start=2):
        if not row.get("id") or not row.get("name"):
            raise ValueError(f"{path.name} 第 {i} 行缺少 id 或 name")
        if row["id"] in seen:
            raise ValueError(f"{path.name} 第 {i} 行 id 重複：{row['id']}")
        seen.add(row["id"])
        if row["cik"] and not (row["cik"].isdigit() and len(row["cik"]) == 10):
            raise ValueError(f"{path.name} 第 {i} 行 cik 必須是 10 位數字：{row['cik']}")
        aliases = [a for a in row["aliases"].split("|") if a]
        companies.append(
            Company(row["id"], row["name"], aliases, row["us_ticker"] or None, row["cik"] or None)
        )
    return companies


def sync_companies(session: Session, companies: list[Company]) -> None:
    """寫入 entities。名稱、別名與美股代碼以 CSV 為準；資料庫多出來的實體不動。"""
    for c in companies:
        values = {"name": c.name, "aliases": c.aliases, "us_ticker": c.us_ticker}
        stmt = insert(Entity).values(id=c.id, type="company", **values)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["id"], set_={k: stmt.excluded[k] for k in values}
            )
        )


@dataclass(frozen=True)
class Agency:
    id: str
    type: str  # country、agency；other_companies.csv 是 company
    name: str
    aliases: list[str]


def read_agencies(
    path: Path = AGENCIES_CSV, types: tuple[str, ...] = ("country", "agency")
) -> list[Agency]:
    """國家與機構（或 other_companies.csv 的公司）。aliases 開頭 = 的詞比對時區分大小寫。
    note 欄只給人看。"""
    with path.open(encoding="utf-8", newline="") as f:
        rows = [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]
    agencies, seen = [], set()
    for i, row in enumerate(rows, start=2):
        if not row.get("id") or not row.get("name"):
            raise ValueError(f"{path.name} 第 {i} 行缺少 id 或 name")
        if row["type"] not in types:
            raise ValueError(f"{path.name} 第 {i} 行 type 必須是 {types}：{row['type']}")
        if row["id"] in seen:
            raise ValueError(f"{path.name} 第 {i} 行 id 重複：{row['id']}")
        seen.add(row["id"])
        agencies.append(Agency(row["id"], row["type"], row["name"], _split_aliases(row["aliases"])))
    return agencies


def read_other_companies(path: Path = OTHER_COMPANIES_CSV) -> list[Agency]:
    return read_agencies(path, ("company",))


def sync_agencies(session: Session, agencies: list[Agency]) -> None:
    """寫入 entities。類型、名稱與別名以 CSV 為準；資料庫多出來的實體不動。"""
    for a in agencies:
        values = {"type": a.type, "name": a.name, "aliases": a.aliases}
        stmt = insert(Entity).values(id=a.id, **values)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["id"], set_={k: stmt.excluded[k] for k in values}
            )
        )
