"""網站後端（FastAPI，spec「畫面規劃」）。只在本機用：預設只聽 127.0.0.1，前端在 localhost:3000。

自用網站，不對外公開：不提供登入，也不要加「買進」「賣出」「目標價」等推介用語或分享功能
（spec「法規注意事項」）。
"""

from collections.abc import Iterator
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from finance_monitor.api import foreign, queries, schemas
from finance_monitor.api.market import MarketCache
from finance_monitor.db.models import EVENT_TYPES
from finance_monitor.db.session import write_session

FRONTEND_ORIGINS = ["http://localhost:3000", "http://127.0.0.1:3000"]


@lru_cache
def overnight_order() -> list[str]:
    """頁首隔夜摘要的顯示順序：seeds/overnight_assets.csv 的列順序。"""
    from finance_monitor.universe import read_overnight_assets

    try:
        return [r["id"] for r in read_overnight_assets()]
    except (OSError, ValueError):
        return []


def create_app(engine: Engine | None = None) -> FastAPI:
    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    app = FastAPI(title="finance-monitor", version="1")
    app.state.engine = engine
    app.state.market = MarketCache()
    app.state.flows = foreign.FlowCache()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=FRONTEND_ORIGINS,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    def session(request: Request) -> Iterator[Session]:
        with Session(request.app.state.engine) as s:
            yield s

    def market(request: Request) -> MarketCache:
        return request.app.state.market

    def flows(request: Request) -> foreign.FlowCache:
        return request.app.state.flows

    SessionDep = Annotated[Session, Depends(session)]
    MarketDep = Annotated[MarketCache, Depends(market)]
    FlowDep = Annotated[foreign.FlowCache, Depends(flows)]

    @app.get("/api/status", response_model=schemas.Status)
    def get_status(s: SessionDep) -> schemas.Status:
        return queries.status(s)

    @app.get("/api/events", response_model=schemas.EventPage)
    def list_events(
        s: SessionDep,
        m: MarketDep,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
        offset: Annotated[int, Query(ge=0)] = 0,
        event_type: Annotated[list[str] | None, Query()] = None,
        min_confidence: Annotated[str | None, Query(pattern="^(high|medium|low)$")] = None,
        first_only: bool = False,
        unreflected_only: bool = False,
    ) -> schemas.EventPage:
        if event_type and not set(event_type) <= set(EVENT_TYPES):
            raise HTTPException(422, f"事件類型只能是 {', '.join(EVENT_TYPES)}")
        return queries.event_page(
            s,
            m,
            limit=limit,
            offset=offset,
            event_types=event_type,
            min_confidence=min_confidence,
            first_only=first_only,
            unreflected_only=unreflected_only,
        )

    @app.get("/api/events/{event_id}", response_model=schemas.EventDetail)
    def get_event(event_id: int, s: SessionDep, m: MarketDep) -> schemas.EventDetail:
        detail = queries.event_detail(s, m, event_id)
        if detail is None:
            raise HTTPException(404, "沒有這個事件")
        return detail

    @app.get("/api/assets", response_model=list[schemas.AssetOut])
    def list_assets(s: SessionDep, q: str | None = None) -> list[schemas.AssetOut]:
        return queries.asset_list(s, q)

    @app.get("/api/assets/{asset_id}", response_model=schemas.StockPage)
    def get_asset(asset_id: str, s: SessionDep, m: MarketDep) -> schemas.StockPage:
        page = queries.stock_page(s, m, asset_id)
        if page is None:
            raise HTTPException(404, "沒有這個標的")
        return page

    @app.get("/api/overnight", response_model=schemas.Overnight)
    def get_overnight(s: SessionDep) -> schemas.Overnight:
        return queries.overnight(s, overnight_order())

    @app.get("/api/calendar", response_model=list[schemas.CalendarItem])
    def get_calendar(
        s: SessionDep, days: Annotated[int, Query(ge=1, le=60)] = 7
    ) -> list[schemas.CalendarItem]:
        return queries.calendar(s, days=days)

    @app.get("/api/foreign/rank", response_model=schemas.ForeignRank)
    def get_foreign_rank(
        s: SessionDep,
        f: FlowDep,
        days: Annotated[int, Query(ge=1, le=60)] = 5,
        side: Annotated[str, Query(pattern="^(buy|sell)$")] = "buy",
        market: Annotated[str | None, Query(pattern="^(TWSE|TPEx)$")] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> schemas.ForeignRank:
        return foreign.rank(s, f, days=days, side=side, market=market, limit=limit)

    @app.get("/api/foreign/accumulation", response_model=schemas.ForeignAccumulation)
    def get_foreign_accumulation(
        s: SessionDep,
        f: FlowDep,
        market: Annotated[str | None, Query(pattern="^(TWSE|TPEx)$")] = None,
    ) -> schemas.ForeignAccumulation:
        return foreign.accumulation(s, f, market=market)

    @app.get("/api/foreign/stocks/{code}", response_model=schemas.ForeignStock)
    def get_foreign_stock(code: str, s: SessionDep, f: FlowDep) -> schemas.ForeignStock:
        page = foreign.stock(s, f, code)
        if page is None:
            raise HTTPException(404, "沒有這檔個股的外資資料")
        return page

    @app.post("/api/impacts/{impact_id}/reviews", response_model=schemas.ReviewOut, status_code=201)
    def post_review(
        impact_id: int, review: schemas.ReviewIn, request: Request
    ) -> schemas.ReviewOut:
        with write_session(request.app.state.engine) as s, s.begin():
            row = queries.add_review(s, impact_id, review)
            if row is None:
                raise HTTPException(404, "沒有這個判斷")
            return schemas.ReviewOut(
                id=row.id, verdict=row.verdict, note=row.note, created_at=row.created_at
            )

    return app
