"""行事曆劇本（spec「經濟行事曆」第 3 點）：排定事件公布前，先算好「高於預期」與「低於預期」
兩種情境下受影響的個股，寫入 calendar_scenarios。劇本是系統計算的結果，不是人工撰寫。

情境用和新聞事件相同的影響映射（impacts.compute_impacts），只是事件是假設的：
- 總經數據與 FOMC：事件類型 MACRO，因子與方向取 ingest/calendar.py 的 Indicator.factors
  （「高於預期」的方向；「低於預期」全部反過來），不經 LLM。
- 國際大廠財報：事件類型 EARN，主角是那家公司，走知識圖譜；「高於預期」surprise 為正。
- surprise 的大小一律是 SURPRISE（1 個標準差），新穎度 1、可信度 A（官方公布）。
- 時點是計算當下：圖譜用今天有效的邊，因子敏感度用現在已估好的版本。
- 因子路徑在新聞事件的判斷裡不計分（impacts.FACTOR_WEIGHT = 0，v0.25），劇本仍用
  FACTOR_WEIGHT 排序：劇本回答的是「這個因子動了，歷史上哪些個股跟著動」，是參考、不是判斷。

每天重算還沒公布、未來 HORIZON 內的排程。結果和上一次相同時不寫入，所以表裡每個排程只有
在圖譜或敏感度改變時才會多一版（變成沒有受影響個股時刪掉舊版）；網站只顯示最新一版
（computed_at 最大）的前 5 檔。
已公布（有實際值）或已經過去的排程不再重算，留下公布前的最後一版。
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import Engine, delete, func, select
from sqlalchemy.orm import Session

from finance_monitor.clock import to_utc, utc_now
from finance_monitor.db.models import CalendarEvent, CalendarScenario
from finance_monitor.db.session import write_session
from finance_monitor.impacts import AssetImpact, EventInput, compute_impacts
from finance_monitor.ingest.calendar import INDICATORS

log = logging.getLogger(__name__)

SURPRISE = 1.0
FACTOR_WEIGHT = 0.5  # 劇本裡因子路徑的權重（spec 關係類型表原本的預設值）
HORIZON = timedelta(days=8)  # 行事曆頁顯示 7 天，多算一天
STORE_TOP = 10  # 每個情境存前幾檔（網站顯示前 5 檔）
SCORE_DIGITS = 4
INDICATOR_BY_CODE = {ind.code: ind for ind in INDICATORS}
SCENARIO_SIGN = {"above": 1, "below": -1}


def scenario_event(cal: CalendarEvent, scenario: str, as_of: datetime) -> EventInput | None:
    """排程在某個情境下的假設事件；沒有對應的因子或公司時回傳 None。"""
    sign = SCENARIO_SIGN[scenario]
    if cal.kind == "earnings":
        if not cal.entity_id:
            return None
        return EventInput(
            event_type="EARN",
            surprise=sign * SURPRISE,
            novelty=1.0,
            credibility="A",
            as_of=as_of,
            subjects=(cal.entity_id,),
        )
    indicator = INDICATOR_BY_CODE.get(cal.indicator)
    if indicator is None or not indicator.factors:
        return None
    return EventInput(
        event_type="MACRO",
        surprise=sign * SURPRISE,
        novelty=1.0,
        credibility="A",
        as_of=as_of,
        factors=tuple((f, d * sign) for f, d in indicator.factors),
    )


def compute_scenario(
    session: Session, cal: CalendarEvent, scenario: str, as_of: datetime
) -> list[AssetImpact]:
    event = scenario_event(cal, scenario, as_of)
    if event is None:
        return []
    return compute_impacts(session, event, factor_weight=FACTOR_WEIGHT)[:STORE_TOP]


def _signature(rows) -> list[tuple[str, float, str]]:
    return sorted((r[0], round(r[1], SCORE_DIGITS), r[2]) for r in rows)


def latest_scenario(session: Session, calendar_event_id: int, scenario: str) -> list[tuple]:
    """最新一版劇本的 (asset_id, score, path_explain)。"""
    computed = session.scalar(
        select(func.max(CalendarScenario.computed_at)).where(
            CalendarScenario.calendar_event_id == calendar_event_id,
            CalendarScenario.scenario == scenario,
        )
    )
    if computed is None:
        return []
    return list(
        session.execute(
            select(
                CalendarScenario.asset_id, CalendarScenario.score, CalendarScenario.path_explain
            ).where(
                CalendarScenario.calendar_event_id == calendar_event_id,
                CalendarScenario.scenario == scenario,
                CalendarScenario.computed_at == computed,
            )
        ).all()
    )


@dataclass
class ScenarioSummary:
    calendar_events: int = 0  # 算過的排程
    written: int = 0  # 有新版本的情境
    unchanged: int = 0
    empty: list[str] = field(default_factory=list)  # 沒有受影響個股的排程


def update_scenarios(engine: Engine, *, now: datetime | None = None) -> ScenarioSummary:
    now = to_utc(now or utc_now())
    summary = ScenarioSummary()
    with Session(engine) as session:
        pending = list(
            session.scalars(
                select(CalendarEvent)
                .where(
                    CalendarEvent.scheduled_at > now,
                    CalendarEvent.scheduled_at <= now + HORIZON,
                    CalendarEvent.actual.is_(None),
                    CalendarEvent.released_at.is_(None),
                )
                .order_by(CalendarEvent.scheduled_at, CalendarEvent.id)
            )
        )
    for cal in pending:
        summary.calendar_events += 1
        found = False
        with write_session(engine) as session, session.begin():
            for scenario in SCENARIO_SIGN:
                impacts = compute_scenario(session, cal, scenario, now)
                found |= bool(impacts)
                new = [(i.asset_id, i.score, i.explain) for i in impacts]
                if _signature(new) == _signature(latest_scenario(session, cal.id, scenario)):
                    summary.unchanged += 1
                    continue
                if not new:
                    # 原本有劇本、現在沒有（例：邊被移除）：表裡沒有「空劇本」的表示法，舊的
                    # 留著會誤導，所以刪掉（劇本只是公布前的計算結果，不是要保留的判斷）
                    session.execute(
                        delete(CalendarScenario).where(
                            CalendarScenario.calendar_event_id == cal.id,
                            CalendarScenario.scenario == scenario,
                        )
                    )
                    summary.written += 1
                    continue
                session.add_all(
                    CalendarScenario(
                        calendar_event_id=cal.id,
                        scenario=scenario,
                        asset_id=asset_id,
                        score=score,
                        path_explain=explain,
                        computed_at=now,
                    )
                    for asset_id, score, explain in new
                )
                summary.written += 1
        if not found:
            summary.empty.append(cal.indicator)
    log.info(
        "行事曆劇本：%d 個排程，%d 個情境有新版本、%d 個不變；沒有受影響個股：%s",
        summary.calendar_events,
        summary.written,
        summary.unchanged,
        "、".join(summary.empty) or "無",
    )
    return summary


def daily_update(engine: Engine | None = None) -> ScenarioSummary:
    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    return update_scenarios(engine)
