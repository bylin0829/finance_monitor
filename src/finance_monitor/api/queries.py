"""網站的查詢（spec「畫面規劃」）。只讀資料庫，唯一的寫入是使用者的覆核（reviews）。

- 事件流只列即時事件（ingest_mode = live）；回補事件只在回測裡用。
- 一個事件有多個 model_version 的判斷時，顯示最新的那一版。
- 已反映程度用隔夜快照與基準係數即時計算（reflection.py），沒有快照時是 None。
"""

from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session

from finance_monitor.api import schemas
from finance_monitor.api.market import EventJudgments, MarketCache, outcomes
from finance_monitor.backtest import Sample, comparable
from finance_monitor.clock import utc_now
from finance_monitor.db.models import (
    Article,
    Asset,
    CalendarEvent,
    CalendarScenario,
    Entity,
    Event,
    EventArticle,
    EventEntity,
    EventFactor,
    FactorExposure,
    Impact,
    ImpactPath,
    OvernightSnapshot,
    Price,
    Relation,
    Review,
)
from finance_monitor.exposures import usable_window_end
from finance_monitor.graph import RELATION_NAMES
from finance_monitor.impacts import AssetImpact, PathContribution, load_event, model_version
from finance_monitor.ingest.calendar import INDICATORS
from finance_monitor.reflection import Reflection, reflections

CARD_IMPACTS = 5
CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}
STOCK_EVENT_DAYS = 90
STOCK_PRICE_DAYS = 180
# 「只看尚未反映」只看這幾天內的事件：更早的事件早就開盤反應過了
UNREFLECTED_DAYS = 7
SCENARIO_TOP = 5
INDICATOR_NAMES = {ind.code: ind.name for ind in INDICATORS}


# ---------- 共用 ----------


def _first_article(session: Session, article_ids: list[int]) -> dict[int, Article]:
    return {a.id: a for a in session.scalars(select(Article).where(Article.id.in_(article_ids)))}


def _article_out(a: Article) -> schemas.ArticleOut:
    return schemas.ArticleOut(
        id=a.id, title=a.title, url=a.url, source=a.source, first_seen_at=a.first_seen_at
    )


def latest_impacts(session: Session, event_ids: list[int]) -> dict[int, list[Impact]]:
    """每個事件最新一版（最後寫入的 model_version）的判斷，依 |score| 由大到小。"""
    rows: dict[int, list[Impact]] = defaultdict(list)
    for impact in session.scalars(
        select(Impact).where(Impact.event_id.in_(event_ids)).order_by(Impact.id)
    ):
        rows[impact.event_id].append(impact)
    result = {}
    for event_id, impacts in rows.items():
        version = impacts[-1].model_version
        latest = [i for i in impacts if i.model_version == version]
        result[event_id] = sorted(latest, key=lambda i: (-abs(i.score), i.asset_id))
    return result


def _paths(session: Session, impact_ids: list[int]) -> dict[int, list[ImpactPath]]:
    paths: dict[int, list[ImpactPath]] = defaultdict(list)
    for p in session.scalars(
        select(ImpactPath).where(ImpactPath.impact_id.in_(impact_ids)).order_by(ImpactPath.id)
    ):
        paths[p.impact_id].append(p)
    return paths


def _assets(session: Session, asset_ids: set[str]) -> dict[str, Asset]:
    return {a.id: a for a in session.scalars(select(Asset).where(Asset.id.in_(asset_ids)))}


def _latest_reviews(session: Session, impact_ids: list[int]) -> dict[int, Review]:
    reviews = {}
    for r in session.scalars(
        select(Review).where(Review.impact_id.in_(impact_ids)).order_by(Review.id)
    ):
        reviews[r.impact_id] = r
    return reviews


def _as_judgment(impact: Impact, paths: list[ImpactPath]) -> AssetImpact:
    return AssetImpact(
        impact.asset_id,
        impact.score,
        [
            PathContribution(p.relation_type, p.source_id, p.contribution, p.path_explain)
            for p in paths
        ],
    )


def _outcome(sample: Sample | None) -> schemas.Outcome | None:
    if sample is None:
        return None
    return schemas.Outcome(
        day=sample.day,
        bucket=sample.bucket,
        car1=sample.car[1],
        car3=sample.car[3],
        car5=sample.car[5],
        drift5=sample.drift[5],
        baseline=sample.baseline,
        overlap=sample.overlap,
    )


def _reflection_out(r: Reflection | None, names: dict[str, str]) -> schemas.ReflectionOut | None:
    if r is None:
        return None
    return schemas.ReflectionOut(
        level=r.level,
        implied=r.implied,
        sigma=r.sigma,
        regressor_id=r.regressor_id,
        regressor_name=names.get(r.regressor_id, r.regressor_id),
        taken_at=r.taken_at,
    )


def _review_out(r: Review | None) -> schemas.ReviewOut | None:
    if r is None:
        return None
    return schemas.ReviewOut(id=r.id, verdict=r.verdict, note=r.note, created_at=r.created_at)


def _cards(
    session: Session,
    cache: MarketCache,
    events: list[Event],
    *,
    full: bool,
) -> list[dict]:
    """事件卡片的共用欄位（dict，詳情頁再補上報導與實體）。full 時列出全部判斷與路徑。"""
    ids = [e.id for e in events]
    firsts = _first_article(session, [e.first_article_id for e in events])
    counts = dict(
        session.execute(
            select(EventArticle.event_id, func.count())
            .where(EventArticle.event_id.in_(ids))
            .group_by(EventArticle.event_id)
        ).all()
    )
    impacts = latest_impacts(session, ids)
    shown = {event_id: rows if full else rows[:CARD_IMPACTS] for event_id, rows in impacts.items()}
    impact_ids = [i.id for rows in shown.values() for i in rows]
    paths = _paths(session, impact_ids)
    reviews = _latest_reviews(session, impact_ids)
    assets = _assets(session, {i.asset_id for rows in shown.values() for i in rows})

    # 事後結果：依事件時間先後
    ordered = sorted(events, key=lambda e: (firsts[e.first_article_id].first_seen_at, e.id))
    judged = [
        EventJudgments(
            e.id,
            load_event(session, e.id),
            [_as_judgment(i, paths[i.id]) for i in shown.get(e.id, [])],
        )
        for e in ordered
        if shown.get(e.id)
    ]
    results = outcomes(session, cache, judged)
    reflected = reflections(
        session,
        cache.get(session, {i.asset_id for rows in shown.values() for i in rows}),
        [
            (
                e.id,
                firsts[e.first_article_id].first_seen_at,
                [(i.asset_id, i.direction) for i in shown[e.id]],
            )
            for e in ordered
            if shown.get(e.id)
        ],
    )
    regressor_names = (
        dict(
            session.execute(
                select(Asset.id, Asset.name).where(
                    Asset.id.in_({r.regressor_id for r in reflected.values()})
                )
            ).all()
        )
        if reflected
        else {}
    )

    cards = []
    for e in events:
        rows = shown.get(e.id, [])
        cards.append(
            {
                "id": e.id,
                "event_type": e.event_type,
                "summary_zh": e.summary_zh,
                "surprise": e.surprise,
                "surprise_source": e.surprise_source,
                "novelty": e.novelty,
                "credibility": e.credibility,
                "first_seen_at": firsts[e.first_article_id].first_seen_at,
                "article": _article_out(firsts[e.first_article_id]),
                "article_count": counts.get(e.id, 1),
                "model_version": rows[0].model_version if rows else None,
                "impacts": [
                    schemas.ImpactOut(
                        id=i.id,
                        asset_id=i.asset_id,
                        code=assets[i.asset_id].code,
                        name=assets[i.asset_id].name,
                        direction=i.direction,
                        score=i.score,
                        confidence=i.confidence,
                        path_explain=i.path_explain.split("；")[0],
                        reflection=_reflection_out(
                            reflected.get((e.id, i.asset_id)), regressor_names
                        ),
                        outcome=_outcome(results.get((e.id, i.asset_id))),
                        paths=[
                            schemas.PathOut(
                                relation_type=p.relation_type,
                                source_id=p.source_id,
                                contribution=p.contribution,
                                path_explain=p.path_explain,
                            )
                            for p in paths[i.id]
                        ]
                        if full
                        else [],
                        review=_review_out(reviews.get(i.id)),
                    )
                    for i in rows
                ],
            }
        )
    return cards


# ---------- 事件流與事件詳情 ----------


def event_page(
    session: Session,
    cache: MarketCache,
    *,
    limit: int = 30,
    offset: int = 0,
    event_types: list[str] | None = None,
    min_confidence: str | None = None,
    first_only: bool = False,
    unreflected_only: bool = False,
    now: datetime | None = None,
) -> schemas.EventPage:
    """unreflected_only：只列前 5 檔裡有「尚未反映」的事件（最近 UNREFLECTED_DAYS 天）。
    已反映程度要逐一計算，所以先算完再分頁。"""
    stmt = (
        select(Event)
        .join(Article, Article.id == Event.first_article_id)
        .where(Article.ingest_mode == "live")
    )
    if event_types:
        stmt = stmt.where(Event.event_type.in_(event_types))
    if first_only:
        stmt = stmt.where(Event.novelty >= 1)
    if min_confidence:
        allowed = [c for c, r in CONFIDENCE_RANK.items() if r >= CONFIDENCE_RANK[min_confidence]]
        stmt = stmt.where(
            exists().where(Impact.event_id == Event.id, Impact.confidence.in_(allowed))
        )
    if unreflected_only:
        since = (now or utc_now()) - timedelta(days=UNREFLECTED_DAYS)
        recent = list(
            session.scalars(
                stmt.where(Article.first_seen_at >= since).order_by(
                    Article.first_seen_at.desc(), Event.id.desc()
                )
            )
        )
        cards = [
            c
            for c in _cards(session, cache, recent, full=False)
            if any(i.reflection and i.reflection.level == "not_yet" for i in c["impacts"])
        ]
        return schemas.EventPage(
            events=[schemas.EventCard(**c) for c in cards[offset : offset + limit]],
            total=len(cards),
        )
    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    events = list(
        session.scalars(
            stmt.order_by(Article.first_seen_at.desc(), Event.id.desc()).limit(limit).offset(offset)
        )
    )
    cards = _cards(session, cache, events, full=False)
    return schemas.EventPage(events=[schemas.EventCard(**c) for c in cards], total=total)


def event_detail(session: Session, cache: MarketCache, event_id: int) -> schemas.EventDetail | None:
    event = session.get(Event, event_id)
    if event is None:
        return None
    (card,) = _cards(session, cache, [event], full=True)
    articles = session.scalars(
        select(Article)
        .join(EventArticle, EventArticle.article_id == Article.id)
        .where(EventArticle.event_id == event_id)
        .order_by(Article.first_seen_at, Article.id)
    )
    entities = [
        schemas.EntityRef(id=entity_id, name=name, role=role, direction=direction)
        for entity_id, name, role, direction in session.execute(
            select(EventEntity.entity_id, Entity.name, EventEntity.role, EventEntity.direction)
            .join(Entity, Entity.id == EventEntity.entity_id)
            .where(EventEntity.event_id == event_id)
            .order_by(EventEntity.role.desc(), EventEntity.entity_id)
        )
    ]
    entities += [
        schemas.EntityRef(id=factor_id, name=name, role="factor", direction=direction)
        for factor_id, name, direction in session.execute(
            select(EventFactor.factor_id, Entity.name, EventFactor.direction)
            .join(Entity, Entity.id == EventFactor.factor_id)
            .where(EventFactor.event_id == event_id)
            .order_by(EventFactor.factor_id)
        )
    ]
    return schemas.EventDetail(
        **card, articles=[_article_out(a) for a in articles], entities=entities
    )


# ---------- 個股頁 ----------


def asset_list(session: Session, q: str | None = None) -> list[schemas.AssetOut]:
    stmt = select(Asset).where(Asset.asset_type == "tw_stock")
    if q:
        stmt = stmt.where(or_(Asset.code.like(f"{q}%"), Asset.name.contains(q)))
    return [_asset_out(a) for a in session.scalars(stmt.order_by(Asset.code))]


def _asset_out(a: Asset) -> schemas.AssetOut:
    return schemas.AssetOut(
        id=a.id, code=a.code, name=a.name, asset_type=a.asset_type, market=a.market
    )


def stock_page(
    session: Session, cache: MarketCache, asset_id: str, *, now: datetime | None = None
) -> schemas.StockPage | None:
    asset = session.get(Asset, asset_id)
    if asset is None:
        return None
    now = now or utc_now()

    prices = list(
        session.execute(
            select(Price.date, Price.close)
            .where(Price.asset_id == asset_id)
            .order_by(Price.date.desc())
            .limit(STOCK_PRICE_DAYS)
        )
    )[::-1]

    # 上線後對這檔個股的所有判斷（每個事件最新一版）
    rows = session.execute(
        select(Impact, Event, Article.first_seen_at)
        .join(Event, Event.id == Impact.event_id)
        .join(Article, Article.id == Event.first_article_id)
        .where(Impact.asset_id == asset_id, Article.ingest_mode == "live")
        .order_by(Article.first_seen_at, Event.id, Impact.id)
    ).all()
    latest: dict[int, tuple[Impact, Event, datetime]] = {}
    for impact, event, seen in rows:
        latest[event.id] = (impact, event, seen)  # 同一事件後寫入的版本覆蓋先前的
    history = sorted(latest.values(), key=lambda r: (r[2], r[1].id))

    since = now - timedelta(days=STOCK_EVENT_DAYS)
    events = [
        schemas.StockEvent(
            event_id=event.id,
            first_seen_at=seen,
            event_type=event.event_type,
            summary_zh=event.summary_zh,
            impact_id=impact.id,
            direction=impact.direction,
            score=impact.score,
            confidence=impact.confidence,
            path_explain=impact.path_explain.split("；")[0],
        )
        for impact, event, seen in reversed(history)
        if seen >= since
    ]

    paths = _paths(session, [impact.id for impact, _, _ in history])
    results = outcomes(
        session,
        cache,
        [
            EventJudgments(event.id, load_event(session, event.id), [_as_judgment(i, paths[i.id])])
            for i, event, _ in history
        ],
    )
    # 和回測相同（spec v0.22）：每個反應日一筆，方向是當天所有非盤中事件的淨方向
    by_day: dict[date, Sample] = {}
    for _, event, _ in history:
        s = results.get((event.id, asset_id))
        if s is not None and s.bucket != "intraday" and s.net and comparable(s):
            by_day[s.day] = s
    n = len(by_day)
    track = schemas.TrackRecord(
        n=n,
        hit_rate=sum(s.net * s.car[1] > 0 for s in by_day.values()) / n if n else None,
        baseline_hit_rate=(
            sum(s.baseline * s.car[1] > 0 for s in by_day.values()) / n if n else None
        ),
    )

    relations = []
    if asset.entity_id:
        relation_rows = session.execute(
            select(Relation, Entity.name)
            .join(Entity, Entity.id == Relation.from_id)
            .where(Relation.to_id == asset.entity_id, Relation.valid_to.is_(None))
            .order_by(Relation.relation_type, Relation.from_id)
        )
        relations = [
            schemas.RelationOut(
                from_id=r.from_id,
                from_name=name,
                relation_type=r.relation_type,
                relation_name=RELATION_NAMES[r.relation_type],
                direction=r.direction,
                weight=r.weight,
                exposure=r.exposure,
                role=r.role,
                verified_at=r.verified_at,
                source_note=r.source_note,
            )
            for r, name in relation_rows
        ]

    exposures = []
    window_end = usable_window_end(session, "factor", now)
    if window_end is not None:
        proxy = select(Asset.id, Asset.entity_id).subquery()
        exposures = [
            schemas.ExposureOut(
                factor_id=factor_id,
                factor_name=factor_name,
                rho=e.rho,
                t_stat=e.t_stat,
                window_end=e.window_end,
            )
            for e, factor_id, factor_name in session.execute(
                select(FactorExposure, proxy.c.entity_id, Entity.name)
                .join(proxy, proxy.c.id == FactorExposure.regressor_id)
                .join(Entity, Entity.id == proxy.c.entity_id)
                .where(
                    FactorExposure.asset_id == asset_id,
                    FactorExposure.model == "factor",
                    FactorExposure.window_end == window_end,
                )
                .order_by(func.abs(FactorExposure.rho).desc())
            )
        ]

    return schemas.StockPage(
        asset=_asset_out(asset),
        prices=[schemas.PricePoint(date=d, close=c) for d, c in prices],
        events=events,
        relations=relations,
        exposures=exposures,
        track_record=track,
    )


# ---------- 行事曆 ----------


def calendar(
    session: Session, *, days: int = 7, now: datetime | None = None
) -> list[schemas.CalendarItem]:
    """未來 days 天（含過去 24 小時，剛公布的還看得到）的排定事件與劇本。"""
    now = now or utc_now()
    rows = list(
        session.scalars(
            select(CalendarEvent)
            .where(
                CalendarEvent.scheduled_at >= now - timedelta(days=1),
                CalendarEvent.scheduled_at <= now + timedelta(days=days),
            )
            .order_by(CalendarEvent.scheduled_at, CalendarEvent.indicator)
        )
    )
    ids = [c.id for c in rows]
    names = dict(
        session.execute(
            select(Entity.id, Entity.name).where(
                Entity.id.in_({c.entity_id for c in rows if c.entity_id})
            )
        ).all()
    )
    linked = dict(
        session.execute(
            select(Event.calendar_event_id, func.min(Event.id))
            .where(Event.calendar_event_id.in_(ids))
            .group_by(Event.calendar_event_id)
        ).all()
    )
    scenarios: dict[tuple[int, str], list[schemas.ScenarioItem]] = defaultdict(list)
    scenario_rows = list(
        session.scalars(
            select(CalendarScenario)
            .where(CalendarScenario.calendar_event_id.in_(ids))
            .order_by(CalendarScenario.id)
        )
    )
    # 每個劇本只取最新一次計算的結果
    computed: dict[tuple[int, str], datetime] = {}
    for s in scenario_rows:
        computed[(s.calendar_event_id, s.scenario)] = s.computed_at
    assets = _assets(session, {s.asset_id for s in scenario_rows})
    for s in sorted(scenario_rows, key=lambda s: -abs(s.score)):
        key = (s.calendar_event_id, s.scenario)
        if s.computed_at != computed[key] or len(scenarios[key]) >= SCENARIO_TOP:
            continue
        a = assets[s.asset_id]
        scenarios[key].append(
            schemas.ScenarioItem(
                asset_id=a.id, code=a.code, name=a.name, score=s.score, path_explain=s.path_explain
            )
        )

    def _name(c: CalendarEvent) -> str:
        if c.indicator in INDICATOR_NAMES:
            return INDICATOR_NAMES[c.indicator]
        if c.kind == "earnings" and c.entity_id:
            return f"{names.get(c.entity_id, c.entity_id)} 財報"
        return c.indicator

    return [
        schemas.CalendarItem(
            id=c.id,
            scheduled_at=c.scheduled_at,
            kind=c.kind,
            indicator=c.indicator,
            name=_name(c),
            consensus=c.consensus,
            previous=c.previous,
            actual=c.actual,
            released_at=c.released_at,
            event_id=linked.get(c.id),
            above=scenarios[(c.id, "above")],
            below=scenarios[(c.id, "below")],
        )
        for c in rows
    ]


# ---------- 隔夜摘要 ----------


def overnight(session: Session, order: list[str] | None = None) -> schemas.Overnight:
    """最近一批隔夜快照。order 是顯示順序（overnight_assets.csv 的列順序），不在裡面的排最後。"""
    taken_at = session.scalar(select(func.max(OvernightSnapshot.taken_at)))
    if taken_at is None:
        return schemas.Overnight(taken_at=None, quotes=[])
    rows = session.execute(
        select(OvernightSnapshot, Asset.name)
        .join(Asset, Asset.id == OvernightSnapshot.asset_id)
        .where(OvernightSnapshot.taken_at == taken_at)
    ).all()
    rank = {asset_id: i for i, asset_id in enumerate(order or [])}
    rows.sort(key=lambda r: (rank.get(r[0].asset_id, len(rank)), r[0].asset_id))
    return schemas.Overnight(
        taken_at=taken_at,
        quotes=[
            schemas.OvernightQuote(
                asset_id=s.asset_id,
                name=name,
                last_price=s.last_price,
                ref_close=s.ref_close,
                change=s.last_price / s.ref_close - 1 if s.ref_close else None,
                last_trade_at=s.last_trade_at,
            )
            for s, name in rows
        ],
    )


# ---------- 覆核與狀態 ----------


def add_review(session: Session, impact_id: int, review: schemas.ReviewIn) -> Review | None:
    if session.get(Impact, impact_id) is None:
        return None
    row = Review(impact_id=impact_id, verdict=review.verdict, note=review.note)
    session.add(row)
    session.flush()
    session.refresh(row)
    return row


def status(session: Session, *, now: datetime | None = None) -> schemas.Status:
    now = now or utc_now()
    return schemas.Status(
        model_version=model_version(),
        latest_price_date=session.scalar(select(func.max(Price.date))),
        latest_article_at=session.scalar(
            select(func.max(Article.first_seen_at)).where(Article.ingest_mode == "live")
        ),
        events_24h=session.scalar(
            select(func.count())
            .select_from(Event)
            .join(Article, Article.id == Event.first_article_id)
            .where(Article.ingest_mode == "live", Article.first_seen_at >= now - timedelta(days=1))
        ),
    )
