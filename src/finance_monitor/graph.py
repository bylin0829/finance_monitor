"""知識圖譜（spec「個股映射」）：主題實體、關係表的同步，以及圖譜路徑。

- seeds/themes.csv：主題實體（type = theme）。positive_means 定義主題變數「上升」是什麼，
  主題曝險邊的方向都以它為準。
- seeds/relations.csv：國際大廠或主題 → 台股公司的邊，是圖譜的唯一來源。改完執行 graph-sync。
  relations 只新增不覆蓋：CSV 新增的邊寫入（valid_from = 同步當天）；內容改了的邊先填舊邊
  的 valid_to、再新增一筆；CSV 拿掉的邊只填 valid_to。比對的鍵是 (from_id, to_id, relation_type)。
- 圖譜路徑最多一層：新聞實體 → 邊 → 台股。方向由「事件類型 × 關係」規則表決定，主題曝險邊
  用邊上的方向。

valid_from 是系統得知的日期；evidence_from 是公開資料最早可查到的日期（早於 2023-01-01 的
一律填 2023-01-01，查不到就留空）。回測的對照組用 evidence_from（spec v0.14）。
"""

import csv
import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.config import ROOT
from finance_monitor.db.models import EVENT_TYPES, RELATION_TYPES, Asset, Entity, Relation

log = logging.getLogger(__name__)

THEMES_CSV = ROOT / "seeds" / "themes.csv"
RELATIONS_CSV = ROOT / "seeds" / "relations.csv"

# spec「知識圖譜的關係類型」的預設權重；CSV 的 weight 留空時用這裡的值
DEFAULT_WEIGHTS = {
    "self": 1.0,
    "supplier": 0.6,
    "customer": 0.3,
    "competitor": 0.4,
    "price_peer": 0.5,
    "theme": 0.5,
    "industry": 0.2,
}
RELATION_NAMES = {
    "self": "自身",
    "supplier": "供應商",
    "customer": "客戶",
    "competitor": "競爭者",
    "price_peer": "同業報價",
    "theme": "主題曝險",
    "industry": "產業",
}
DEFAULT_EXPOSURE = 0.5  # 曝險比例未知時
STALE_DAYS = 365  # 超過這麼久沒確認的邊降權
STALE_FACTOR = 0.5

# spec「方向規則表」：+1 同向、−1 反向、0 只顯示路徑不計分。theme 用邊上的方向，不在表裡。
_RULE_ROWS = {
    "self": (1, 1, 1, 1, 1, 1, 1, 1, 1),
    "supplier": (1, 1, 1, 1, 1, 1, 1, 1, 1),
    "customer": (0, 0, 0, 1, 1, 0, -1, 0, 1),
    "competitor": (0, -1, -1, -1, -1, 0, 0, -1, -1),
    "price_peer": (1, 1, -1, 1, 1, 1, 1, 1, 1),
    "industry": (1, 1, 1, 1, 1, 1, 1, 1, 1),
}
DIRECTION_RULES = {
    relation: dict(zip(EVENT_TYPES, row, strict=True)) for relation, row in _RULE_ROWS.items()
}

GRAPH_MODES = ("as_of", "current", "evidence")

RELATION_FIELDS = (
    "direction",
    "weight",
    "exposure",
    "evidence_from",
    "verified_at",
    "role",
    "source_note",
)


# ---------- 主題 ----------


@dataclass(frozen=True)
class Theme:
    id: str
    name: str
    aliases: list[str]
    positive_means: str


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as f:
        return [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


def read_themes(path: Path = THEMES_CSV) -> list[Theme]:
    themes, seen = [], set()
    for i, row in enumerate(_read_csv(path), start=2):
        missing = [c for c in ("id", "name", "positive_means") if not row.get(c)]
        if missing:
            raise ValueError(f"{path.name} 第 {i} 行缺少欄位：{missing}")
        if row["id"] in seen:
            raise ValueError(f"{path.name} 第 {i} 行 id 重複：{row['id']}")
        seen.add(row["id"])
        aliases = [a for a in row.get("aliases", "").split("|") if a]
        themes.append(Theme(row["id"], row["name"], aliases, row["positive_means"]))
    return themes


def sync_themes(session: Session, themes: list[Theme]) -> None:
    """寫入 entities（type = theme）。名稱與別名以 CSV 為準；資料庫多出來的不動。"""
    for t in themes:
        values = {"type": "theme", "name": t.name, "aliases": t.aliases}
        stmt = insert(Entity).values(id=t.id, **values)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=["id"], set_={k: stmt.excluded[k] for k in values}
            )
        )


# ---------- 關係表 ----------


@dataclass(frozen=True)
class EdgeSpec:
    from_id: str
    to_id: str
    relation_type: str
    direction: int
    weight: float
    exposure: float | None
    evidence_from: date | None
    verified_at: date
    role: str | None
    source_note: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.from_id, self.to_id, self.relation_type)


def _date(value: str, where: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{where}：日期格式要是 YYYY-MM-DD：{value}") from None


def read_relations(
    path: Path = RELATIONS_CSV,
    *,
    companies: set[str],
    themes: set[str],
    tw_names: dict[str, str],
) -> list[EdgeSpec]:
    """讀關係表並檢查。companies、themes 是合法的起點；tw_names 是台股公司實體 id → 名稱，
    to_name 必須和股票池的名稱相同（避免代號打錯）。"""
    edges, seen = [], set()
    for i, row in enumerate(_read_csv(path), start=2):
        where = f"{path.name} 第 {i} 行"
        missing = [
            c
            for c in ("from_id", "to_id", "to_name", "relation_type", "verified_at", "source_note")
            if not row.get(c)
        ]
        if missing:
            raise ValueError(f"{where} 缺少欄位：{missing}")
        rel = row["relation_type"]
        if rel not in RELATION_TYPES or rel == "self":
            raise ValueError(f"{where} relation_type 不合法（self 不用建邊）：{rel}")
        if row["to_id"] not in tw_names:
            raise ValueError(f"{where} to_id 不是股票池的台股公司：{row['to_id']}")
        if tw_names[row["to_id"]] != row["to_name"]:
            raise ValueError(
                f"{where} to_name 和股票池不符：{row['to_name']} ≠ {tw_names[row['to_id']]}"
            )
        if rel == "theme":
            if row["from_id"] not in themes:
                raise ValueError(f"{where} 主題曝險邊的起點要是主題：{row['from_id']}")
            if row["direction"] not in ("1", "-1"):
                raise ValueError(f"{where} 主題曝險邊必須填 direction（1 或 -1）")
        else:
            if row["from_id"] not in companies:
                raise ValueError(f"{where} 起點要是國際大廠：{row['from_id']}")
            if row["direction"] not in ("", "1"):
                raise ValueError(f"{where} 非主題邊的方向由規則表決定，direction 留空或填 1")
        exposure = float(row["exposure"]) if row.get("exposure") else None
        if exposure is not None and not 0 <= exposure <= 1:
            raise ValueError(f"{where} exposure 要在 0 到 1 之間：{exposure}")
        edge = EdgeSpec(
            from_id=row["from_id"],
            to_id=row["to_id"],
            relation_type=rel,
            direction=int(row["direction"] or 1),
            weight=float(row["weight"]) if row.get("weight") else DEFAULT_WEIGHTS[rel],
            exposure=exposure,
            evidence_from=_date(row.get("evidence_from", ""), where),
            verified_at=_date(row["verified_at"], where),  # type: ignore[arg-type]
            role=row.get("role") or None,
            source_note=row["source_note"],
        )
        if edge.key in seen:
            raise ValueError(f"{where} 重複的邊：{edge.key}")
        seen.add(edge.key)
        edges.append(edge)
    return edges


@dataclass
class GraphSyncResult:
    added: list[tuple[str, str, str]] = field(default_factory=list)
    changed: list[tuple[str, str, str]] = field(default_factory=list)
    closed: list[tuple[str, str, str]] = field(default_factory=list)


def sync_relations(session: Session, edges: list[EdgeSpec], today: date) -> GraphSyncResult:
    """讓目前有效的邊（valid_to 為空）和 CSV 一致，只新增與填 valid_to，不改其他欄位。"""
    result = GraphSyncResult()
    current = {
        (r.from_id, r.to_id, r.relation_type): r
        for r in session.scalars(select(Relation).where(Relation.valid_to.is_(None)))
    }
    wanted = {e.key: e for e in edges}
    for key, rel in current.items():
        edge = wanted.get(key)
        if edge is not None and all(getattr(rel, f) == getattr(edge, f) for f in RELATION_FIELDS):
            continue
        rel.valid_to = today
        (result.changed if edge is not None else result.closed).append(key)
    session.flush()  # 先關閉舊邊，再新增
    for key, edge in wanted.items():
        if key in current and key not in result.changed:
            continue
        session.add(
            Relation(
                from_id=edge.from_id,
                to_id=edge.to_id,
                relation_type=edge.relation_type,
                valid_from=today,
                **{f: getattr(edge, f) for f in RELATION_FIELDS},
            )
        )
        if key not in current:
            result.added.append(key)
    return result


def graph_inputs(session: Session) -> tuple[set[str], set[str], dict[str, str]]:
    """read_relations 需要的 (國際大廠, 主題, 台股公司 id → 名稱)，從資料庫取
    （先跑 universe-sync 與 sync_themes）。"""
    companies = set(
        session.scalars(select(Entity.id).where(Entity.type == "company", Entity.tw_code.is_(None)))
    )
    themes = set(session.scalars(select(Entity.id).where(Entity.type == "theme")))
    tw_names = dict(
        session.execute(select(Entity.id, Entity.name).where(Entity.tw_code.is_not(None))).all()
    )
    return companies, themes, tw_names


# ---------- 圖譜路徑 ----------


@dataclass(frozen=True)
class GraphPath:
    source_id: str  # 路徑的起點：新聞主角或主題
    asset_id: str
    relation_type: str
    direction: int  # 0 = 只顯示路徑，不計分
    weight: float
    exposure: float
    explain: str
    relation_id: int | None  # self 沒有邊


def edge_direction(event_type: str, relation_type: str, edge_direction: int) -> int:
    if relation_type == "theme":
        return edge_direction
    return DIRECTION_RULES[relation_type][event_type] * edge_direction


def graph_paths(
    session: Session,
    subject_ids: list[str],
    event_type: str,
    as_of: date,
    *,
    mode: str = "as_of",
) -> list[GraphPath]:
    """事件實體（國際大廠、主題或台股公司）走一層到台股的所有路徑。

    mode 決定用哪一版圖譜（GRAPH_MODES）：
    - as_of：as_of 當天有效的邊（valid_from／valid_to，系統當時知道的），上線判斷用。
    - current：目前有效的邊，不管 valid_from。回測用：第一版圖譜是現在才建的，回補的歷史事件
      用 as_of 會一條邊都沒有（spec「避免自欺的規則」：命中率可能偏高）。
    - evidence：目前有效、且 evidence_from 不晚於 as_of 的邊（回測對照組）。
    """
    if event_type not in EVENT_TYPES:
        raise ValueError(f"事件類型不合法：{event_type}")
    if mode not in GRAPH_MODES:
        raise ValueError(f"圖譜模式不合法：{mode}")
    stmt = select(Relation).where(Relation.from_id.in_(subject_ids))
    if mode == "current":
        stmt = stmt.where(Relation.valid_to.is_(None))
    elif mode == "evidence":
        stmt = stmt.where(Relation.valid_to.is_(None), Relation.evidence_from <= as_of)
    else:
        stmt = stmt.where(
            Relation.valid_from <= as_of,
            or_(Relation.valid_to.is_(None), Relation.valid_to > as_of),
        )
    edges = list(session.scalars(stmt.order_by(Relation.id)))
    entity_ids = set(subject_ids) | {e.to_id for e in edges}
    names = dict(
        session.execute(select(Entity.id, Entity.name).where(Entity.id.in_(entity_ids))).all()
    )
    assets = dict(
        session.execute(
            select(Asset.entity_id, Asset.id).where(Asset.entity_id.in_(entity_ids))
        ).all()
    )

    paths = []
    for subject in subject_ids:
        if subject in assets:  # 新聞主角就是台股公司
            paths.append(
                GraphPath(
                    source_id=subject,
                    asset_id=assets[subject],
                    relation_type="self",
                    direction=1,
                    weight=DEFAULT_WEIGHTS["self"],
                    exposure=1.0,
                    explain=f"{names.get(subject, subject)} 本身",
                    relation_id=None,
                )
            )
    for e in edges:
        if e.to_id not in assets:
            log.warning("邊 %s 指向的公司沒有對應的標的：%s", e.id, e.to_id)
            continue
        direction = edge_direction(event_type, e.relation_type, e.direction)
        weight = e.weight
        if (as_of - e.verified_at) > timedelta(days=STALE_DAYS):
            weight *= STALE_FACTOR
        role = f"（{e.role}）" if e.role else ""
        if e.relation_type == "theme":
            sign = "同向" if e.direction > 0 else "反向"
            middle = f"主題曝險・{sign}"
        else:
            middle = RELATION_NAMES[e.relation_type]
        paths.append(
            GraphPath(
                source_id=e.from_id,
                asset_id=assets[e.to_id],
                relation_type=e.relation_type,
                direction=direction,
                weight=weight,
                exposure=e.exposure if e.exposure is not None else DEFAULT_EXPOSURE,
                explain=f"{names.get(e.from_id, e.from_id)} → {middle} → "
                f"{names.get(e.to_id, e.to_id)}{role}",
                relation_id=e.id,
            )
        )
    return paths
