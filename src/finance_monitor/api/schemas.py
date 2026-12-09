"""API 的回應格式。時間一律是 UTC（ISO 8601），由前端轉成台北時間顯示。"""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field


class ArticleOut(BaseModel):
    id: int
    title: str
    url: str
    source: str
    first_seen_at: datetime


class Outcome(BaseModel):
    """判斷的事後結果：反應日起的累積異常報酬，以及同一天「照抄隔夜」基準的方向。"""

    day: date  # 反應日
    bucket: str  # before_us_close／after_us_close／intraday
    car1: float | None
    car3: float | None
    car5: float | None
    drift5: float | None  # 反應日開盤到第 5 個交易日收盤
    baseline: int  # 基準預測的方向，0 = 沒有預測
    overlap: bool  # 同一天還有其他事件影響這檔個股


class ReflectionOut(BaseModel):
    """已反映程度：反應日開盤前的隔夜快照 × 照抄隔夜基準係數（reflection.py）。"""

    level: Literal["mostly", "partial", "not_yet"]
    implied: float  # 隔夜隱含異常報酬
    sigma: float  # 這檔個股日異常報酬的標準差
    regressor_id: str
    regressor_name: str
    taken_at: datetime


class ReviewOut(BaseModel):
    id: int
    verdict: Literal["agree", "disagree"]
    note: str | None
    created_at: datetime


class PathOut(BaseModel):
    relation_type: str
    source_id: str
    contribution: float
    path_explain: str


class ImpactOut(BaseModel):
    id: int
    asset_id: str
    code: str
    name: str
    direction: int
    score: float
    confidence: str
    path_explain: str  # 最主要的一條路徑
    reflection: ReflectionOut | None = None  # 沒有隔夜快照或基準係數時是 None
    outcome: Outcome | None = None
    paths: list[PathOut] = Field(default_factory=list)
    review: ReviewOut | None = None  # 最新的一筆覆核


class EventCard(BaseModel):
    id: int
    event_type: str
    summary_zh: str
    surprise: float
    surprise_source: str
    novelty: float
    credibility: str
    first_seen_at: datetime
    article: ArticleOut
    article_count: int
    model_version: str | None
    impacts: list[ImpactOut]  # 事件流：前 5 檔；詳情頁：全部


class EntityRef(BaseModel):
    id: str
    name: str
    role: str  # subject／related／theme／factor
    direction: int | None = None


class EventDetail(EventCard):
    articles: list[ArticleOut]
    entities: list[EntityRef]


class EventPage(BaseModel):
    events: list[EventCard]
    total: int


class PricePoint(BaseModel):
    date: date
    close: float


class StockEvent(BaseModel):
    event_id: int
    first_seen_at: datetime
    event_type: str
    summary_zh: str
    impact_id: int
    direction: int
    score: float
    confidence: str
    path_explain: str


class RelationOut(BaseModel):
    from_id: str
    from_name: str
    relation_type: str
    relation_name: str
    direction: int
    weight: float
    exposure: float | None
    role: str | None
    verified_at: date
    source_note: str


class ExposureOut(BaseModel):
    factor_id: str
    factor_name: str
    rho: float
    t_stat: float
    window_end: date


class TrackRecord(BaseModel):
    """這檔個股過去的判斷（上線後的）在同一批樣本上和基準比較的 1 日命中率。
    每個反應日一筆：同一天的事件（不含盤中）分數加總，方向取淨方向。"""

    n: int  # 反應日的天數
    hit_rate: float | None
    baseline_hit_rate: float | None


class AssetOut(BaseModel):
    id: str
    code: str
    name: str
    asset_type: str
    market: str | None


class StockPage(BaseModel):
    asset: AssetOut
    prices: list[PricePoint]
    events: list[StockEvent]
    relations: list[RelationOut]
    exposures: list[ExposureOut]
    track_record: TrackRecord


class ScenarioItem(BaseModel):
    asset_id: str
    code: str
    name: str
    score: float
    path_explain: str


class CalendarItem(BaseModel):
    id: int
    scheduled_at: datetime
    kind: str
    indicator: str
    name: str
    consensus: float | None
    previous: float | None
    actual: float | None
    released_at: datetime | None
    event_id: int | None  # 公布後對應的事件
    above: list[ScenarioItem]
    below: list[ScenarioItem]


class ReviewIn(BaseModel):
    verdict: Literal["agree", "disagree"]
    note: str | None = Field(default=None, max_length=1000)


class OvernightQuote(BaseModel):
    asset_id: str
    name: str
    last_price: float
    ref_close: float | None
    change: float | None  # last_price / ref_close − 1
    last_trade_at: datetime | None


class Overnight(BaseModel):
    """最近一次隔夜快照（頁首的隔夜摘要）；還沒有快照時 taken_at 是 None。"""

    taken_at: datetime | None
    quotes: list[OvernightQuote]


class Status(BaseModel):
    model_version: str
    latest_price_date: date | None
    latest_article_at: datetime | None
    events_24h: int


# ---------- 外資籌碼（spec「外資籌碼觀察」v0.26） ----------
# 股數一律是「股」，前端換成張；比率與報酬是小數（0.05 = 5%）。


class ForeignRankRow(BaseModel):
    code: str
    name: str
    market: str
    asset_id: str | None  # 在股票池裡的個股才有個股頁
    net: float  # 外資買賣超股數（不含外資自營商）
    net_value: float  # 逐日買賣超股數 × 收盤價（元）
    trust_net: float  # 投信買賣超股數
    net_pct: float | None  # 占同期成交量
    ratio: float | None  # 外資持股比率
    ratio_change: float | None
    ret: float | None  # 同期報酬
    close: float | None


class ForeignRank(BaseModel):
    day: date | None  # 最近一個有買賣超資料的交易日
    days: int
    side: Literal["buy", "sell"]
    market: str | None
    rows: list[ForeignRankRow]


class ConditionOut(BaseModel):
    key: str
    label: str
    met: bool
    required: bool
    detail: str


class SignalOut(BaseModel):
    code: str
    name: str
    market: str
    asset_id: str | None
    candidate: bool
    met: int
    eligible: bool  # 成交太少或資料不齊的個股不列為候選
    net_sum: float
    net_pct: float | None
    conditions: list[ConditionOut]


class ForeignAccumulation(BaseModel):
    day: date | None
    rules: dict[str, float]
    candidates: list[SignalOut]


class FlowPoint(BaseModel):
    date: date
    close: float | None
    foreign_net: float | None
    trust_net: float | None
    foreign_ratio: float | None


class ForeignStock(BaseModel):
    code: str
    name: str
    market: str
    asset_id: str | None
    day: date | None
    series: list[FlowPoint]
    signal: SignalOut | None
