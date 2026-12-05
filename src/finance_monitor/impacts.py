"""影響映射（spec「個股映射」第三步、「系統架構」第 3 階段）：事件 → 受影響的標的。

每個標的的分數是所有路徑貢獻的加總，路徑最多一層：

  貢獻 = 強度 × dir × w × exposure × novelty × c

- 圖譜路徑・主角：新聞主角（公司）→ 邊 → 台股，或主角本身就是台股（自身）。
  強度 = surprise（正負號是對主角的好壞），dir 由「事件類型 × 關係」方向規則表決定。
- 圖譜路徑・主題：事件的主題 → 主題曝險邊 → 台股。
  強度 = |surprise| × 事件對主題的方向，dir 是邊上的方向（都以 positive_means 為準）。
  主角是公司時，surprise 的正負號是對主角的好壞，和主題變數的方向無關，所以只取大小。
- 因子路徑：事件的因子 → 因子曝險 → 台股。
  強度 = |surprise| × 事件對因子的方向，dir × exposure = ρ（以因子方向為準），w = FACTOR_WEIGHT。
  ρ 只用事件當時已估好的那一版（exposures.usable_window_end），只有 |t| ≥ 2 的才存在。
  v0.25 起 FACTOR_WEIGHT = 0：因子路徑只顯示、不計分（和方向規則表為 0 的路徑相同），
  理由見 docs/analysis/2026-12-05-scoring-options.md。行事曆劇本另外傳入自己的權重。
- c 是可信度係數；novelty 是新穎度。

surprise = 0（完全符合預期）的事件沒有判斷。方向規則表為 0 的路徑只顯示、不計分，
留在 impact_paths（contribution = 0），但只有這種路徑的標的不寫入 impacts。

信心度要等歷史回測（里程碑 4）算出各組命中率才有，在那之前一律為「低」：只顯示、不發警示。

時間點：as_of 是事件第一則新聞的 first_seen_at。圖譜用 as_of 當天（台北日期）有效的邊，
因子敏感度用 as_of 當時已估好的版本，所以晚一點補算也會得到同樣的結果。

model_version 是計分設定（權重、方向規則、可信度係數、公式版本）的雜湊，設定一改就變；
impacts 只新增不修改，新版本的判斷另外寫入。
"""

import hashlib
import json
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import Engine, exists, select
from sqlalchemy.orm import Session, aliased

from finance_monitor.clock import TAIPEI, to_utc
from finance_monitor.db.models import (
    Article,
    Asset,
    Entity,
    Event,
    EventEntity,
    EventFactor,
    FactorExposure,
    Impact,
    ImpactPath,
)
from finance_monitor.db.session import write_session
from finance_monitor.exposures import T_MIN, usable_window_end
from finance_monitor.graph import (
    DEFAULT_EXPOSURE,
    DEFAULT_WEIGHTS,
    DIRECTION_RULES,
    STALE_DAYS,
    STALE_FACTOR,
    graph_paths,
)

log = logging.getLogger(__name__)

# 公式本身（不是參數）改了要手動加一，讓 model_version 改變
FORMULA_VERSION = 1
CREDIBILITY_COEF = {"A": 1.0, "B": 0.8, "C": 0.4}
# 因子曝險的計分權重。2 年回測中因子路徑對異常報酬沒有判斷力（就算完全知道因子當天的變動，
# ρ × 變動的方向命中率也只有 48% 到 52%），又佔了九成以上的樣本、讓淨方向七成以上看空，
# 所以 v0.25 起不計分；要重新評估時改回 0.5 再跑回測。
FACTOR_WEIGHT = 0.0
HORIZON = 1  # 第一版的判斷以 1 日異常報酬為準；3、5 日由回測另外統計
DEFAULT_CONFIDENCE = "low"  # 回測算出命中率之前
SCORE_DIGITS = 4


def model_version() -> str:
    config = {
        "formula": FORMULA_VERSION,
        "weights": DEFAULT_WEIGHTS,
        "rules": DIRECTION_RULES,
        "default_exposure": DEFAULT_EXPOSURE,
        "stale": [STALE_DAYS, STALE_FACTOR],
        "credibility": CREDIBILITY_COEF,
        "factor_weight": FACTOR_WEIGHT,
        "t_min": T_MIN,
    }
    text = json.dumps(config, sort_keys=True, ensure_ascii=False)
    return "m-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


@dataclass(frozen=True)
class EventInput:
    event_type: str
    surprise: float
    novelty: float
    credibility: str
    as_of: datetime  # 第一則新聞的 first_seen_at
    subjects: tuple[str, ...] = ()
    themes: tuple[tuple[str, int], ...] = ()  # (主題, 方向)
    factors: tuple[tuple[str, int], ...] = ()  # (因子, 方向)


@dataclass(frozen=True)
class PathContribution:
    relation_type: str  # 關係類型，因子路徑是 factor
    source_id: str
    contribution: float
    explain: str
    relation_id: int | None = None
    exposure_id: int | None = None


@dataclass
class AssetImpact:
    asset_id: str
    score: float
    paths: list[PathContribution] = field(default_factory=list)

    @property
    def direction(self) -> int:
        return 1 if self.score > 0 else -1

    @property
    def explain(self) -> str:
        """各路徑的理由，貢獻大的在前；不計分的路徑標註在後面。"""
        scored = [p.explain for p in self.paths if p.contribution != 0]
        shown = [f"{p.explain}（不計分）" for p in self.paths if p.contribution == 0]
        return "；".join(scored + shown)


def _arrow(direction: int) -> str:
    return "↑" if direction > 0 else "↓"


def _factor_paths(
    session: Session, factors: tuple[tuple[str, int], ...], as_of: datetime
) -> list[tuple[str, str, int, float, int, str]]:
    """(asset_id, 因子, 事件方向, ρ, exposure_id, 理由)。只用 as_of 當時已估好的版本。"""
    if not factors:
        return []
    window_end = usable_window_end(session, "factor", as_of)
    if window_end is None:
        return []
    directions = dict(factors)
    proxy, target = aliased(Asset), aliased(Asset)
    rows = session.execute(
        select(FactorExposure, proxy.entity_id, target.name, Entity.name)
        .join(proxy, proxy.id == FactorExposure.regressor_id)
        .join(target, target.id == FactorExposure.asset_id)
        .join(Entity, Entity.id == proxy.entity_id)
        .where(
            FactorExposure.model == "factor",
            FactorExposure.window_end == window_end,
            proxy.entity_id.in_(directions),
        )
        .order_by(FactorExposure.id)
    ).all()
    paths = []
    for exposure, factor_id, asset_name, factor_name in rows:
        if abs(exposure.t_stat) < T_MIN:
            continue
        d = directions[factor_id]
        same = "同向" if exposure.rho > 0 else "反向"
        explain = (
            f"{factor_name}{_arrow(d)} → 因子曝險 → {asset_name}"
            f"（歷史上{same}，ρ = {exposure.rho:.2f}）"
        )
        paths.append((exposure.asset_id, factor_id, d, exposure.rho, exposure.id, explain))
    return paths


def compute_impacts(
    session: Session,
    event: EventInput,
    *,
    graph: str = "as_of",
    factor_weight: float = FACTOR_WEIGHT,
) -> list[AssetImpact]:
    """事件影響的標的，依 |score| 由大到小。graph 是圖譜的版本（見 graph_paths 的 mode）：
    上線判斷用 as_of，回測用 current 與對照組 evidence。factor_weight 是因子路徑的權重，
    判斷用預設值（0，不計分）；行事曆劇本傳入自己的權重。"""
    if event.surprise == 0:
        return []
    base = event.novelty * CREDIBILITY_COEF[event.credibility]
    magnitude = abs(event.surprise)
    graph_day = to_utc(event.as_of).astimezone(TAIPEI).date()
    by_asset: dict[str, list[PathContribution]] = defaultdict(list)

    if event.subjects:
        for p in graph_paths(
            session, list(event.subjects), event.event_type, graph_day, mode=graph
        ):
            value = event.surprise * p.direction * p.weight * p.exposure * base
            by_asset[p.asset_id].append(
                PathContribution(p.relation_type, p.source_id, value, p.explain, p.relation_id)
            )

    theme_dirs = dict(event.themes)
    if theme_dirs:
        for p in graph_paths(session, list(theme_dirs), event.event_type, graph_day, mode=graph):
            d = theme_dirs[p.source_id]
            value = magnitude * d * p.direction * p.weight * p.exposure * base
            # 「記憶體報價 → 主題曝險・同向 → 南亞科」→「記憶體報價↑ → …」
            explain = p.explain.replace(" → ", f"{_arrow(d)} → ", 1)
            by_asset[p.asset_id].append(
                PathContribution(p.relation_type, p.source_id, value, explain, p.relation_id)
            )

    for asset_id, factor_id, d, rho, exposure_id, explain in _factor_paths(
        session, event.factors, event.as_of
    ):
        value = magnitude * d * rho * factor_weight * base
        by_asset[asset_id].append(
            PathContribution("factor", factor_id, value, explain, exposure_id=exposure_id)
        )

    impacts = []
    for asset_id, paths in by_asset.items():
        score = round(sum(p.contribution for p in paths), SCORE_DIGITS)
        if score == 0:
            continue
        paths = sorted(paths, key=lambda p: -abs(p.contribution))
        rounded = [
            PathContribution(
                p.relation_type,
                p.source_id,
                round(p.contribution, SCORE_DIGITS),
                p.explain,
                p.relation_id,
                p.exposure_id,
            )
            for p in paths
        ]
        impacts.append(AssetImpact(asset_id, score, rounded))
    impacts.sort(key=lambda i: (-abs(i.score), i.asset_id))
    return impacts


def load_event(session: Session, event_id: int) -> EventInput:
    event = session.get(Event, event_id)
    if event is None:
        raise ValueError(f"沒有事件 {event_id}")
    as_of = session.scalar(
        select(Article.first_seen_at).where(Article.id == event.first_article_id)
    )
    entities = session.execute(
        select(EventEntity.entity_id, EventEntity.role, EventEntity.direction)
        .where(EventEntity.event_id == event_id)
        .order_by(EventEntity.entity_id)
    ).all()
    factors = session.execute(
        select(EventFactor.factor_id, EventFactor.direction)
        .where(EventFactor.event_id == event_id)
        .order_by(EventFactor.factor_id)
    ).all()
    return EventInput(
        event_type=event.event_type,
        surprise=event.surprise,
        novelty=event.novelty,
        credibility=event.credibility,
        as_of=as_of,
        subjects=tuple(e for e, role, _ in entities if role == "subject"),
        themes=tuple((e, d) for e, role, d in entities if role == "theme" and d),
        factors=tuple((f, d) for f, d in factors),
    )


def write_impacts(
    session: Session,
    event_id: int,
    impacts: list[AssetImpact],
    *,
    version: str,
    graph_as_of: datetime,
) -> None:
    for item in impacts:
        row = Impact(
            event_id=event_id,
            asset_id=item.asset_id,
            score=item.score,
            direction=item.direction,
            confidence=DEFAULT_CONFIDENCE,
            horizon=HORIZON,
            path_explain=item.explain,
            model_version=version,
            graph_as_of=graph_as_of,
        )
        session.add(row)
        session.flush()
        for p in item.paths:
            session.add(
                ImpactPath(
                    impact_id=row.id,
                    relation_type=p.relation_type,
                    source_id=p.source_id,
                    relation_id=p.relation_id,
                    exposure_id=p.exposure_id,
                    contribution=p.contribution,
                    path_explain=p.explain,
                )
            )


@dataclass
class ImpactSummary:
    events: int = 0  # 算過的事件
    with_impacts: int = 0  # 其中有判斷的事件
    impacts: int = 0


def update_impacts(engine: Engine, event_ids: list[int] | None = None) -> ImpactSummary:
    """替事件寫入目前 model_version 的判斷；已經寫過的事件略過。

    event_ids 為 None 時處理所有還沒有這一版判斷的即時事件。沒有任何路徑的事件不會留下紀錄，
    所以每次都會重算一次（不呼叫 LLM，只是查表）。

    回補的事件不寫入 impacts：impacts 是系統「當時」的判斷，回補事件發生時系統還不存在，
    回測（backtest.py）直接呼叫 compute_impacts，不經過這張表。
    """
    version = model_version()
    summary = ImpactSummary()
    with Session(engine) as session:
        stmt = (
            select(Event.id)
            .join(Article, Article.id == Event.first_article_id)
            .where(
                Article.ingest_mode == "live",
                ~exists().where(Impact.event_id == Event.id, Impact.model_version == version),
            )
        )
        if event_ids is not None:
            stmt = stmt.where(Event.id.in_(event_ids))
        pending = list(session.scalars(stmt.order_by(Event.id)))
    for event_id in pending:
        with write_session(engine) as session, session.begin():
            event = load_event(session, event_id)
            impacts = compute_impacts(session, event)
            write_impacts(session, event_id, impacts, version=version, graph_as_of=event.as_of)
        summary.events += 1
        summary.impacts += len(impacts)
        summary.with_impacts += bool(impacts)
    log.info(
        "影響映射（%s）：%d 個事件，其中 %d 個有判斷，共 %d 筆",
        version,
        summary.events,
        summary.with_impacts,
        summary.impacts,
    )
    return summary
