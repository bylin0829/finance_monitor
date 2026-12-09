"""資料表定義，對應 spec「資料庫結構」一節。

資料庫是 SQLite。只新增、不修改的表（impacts、impact_paths、factor_exposures）與只能補 valid_to 的
relations，由 migration 裡的資料庫觸發器強制，不只靠程式自律。

SQLite 的型別約定：
- 時間一律用 UTCDateTime（存 UTC，拒絕沒有時區的時間）。
- 主鍵用 Integer：SQLite 只有 INTEGER PRIMARY KEY 會自動編號，BIGINT 不會（值仍是 64 位元）。
- 清單用 JSON（SQLite 沒有陣列型別）。
"""

import datetime as dt
from datetime import date, datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    Double,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from finance_monitor.db.types import UTCDateTime

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

EVENT_TYPES = ("EARN", "ORDER", "CAPEX", "TRADE", "GEO", "MACRO", "COMM", "REG", "SUPPLY")
ENTITY_TYPES = ("company", "theme", "country", "agency", "factor")
RELATION_TYPES = ("self", "supplier", "customer", "competitor", "price_peer", "theme", "industry")
ASSET_TYPES = ("tw_stock", "index", "fx", "rate", "commodity", "adr", "future")
SURPRISE_SOURCES = ("consensus", "market_implied", "guidance", "llm")
CREDIBILITY = ("A", "B", "C")
CONFIDENCE = ("high", "medium", "low")
EXPOSURE_MODELS = ("factor", "baseline", "baseline_raw")
CALENDAR_KINDS = ("data", "central_bank", "earnings")
SCENARIOS = ("above", "below")
VERDICTS = ("agree", "disagree")
INGEST_MODES = ("live", "backfill")
ADJUSTMENT_KINDS = ("ex_rights", "capital_reduction", "par_value_change")
TW_MARKETS = ("TWSE", "TPEx")
# ok：抽出事件；irrelevant：與台股無關；
# duplicate：和 72 小時內已處理的新聞是同一則報導，沿用它的結果；
# invalid：重跑一次仍不合格式，送人工；refused：模型拒答
EXTRACTION_STATUSES = ("ok", "irrelevant", "duplicate", "invalid", "refused")
EXTRACTION_MODES = ("full", "title")
EVENT_ENTITY_ROLES = ("subject", "related", "theme")
# impact_paths 的路徑類型：知識圖譜的關係類型，加上因子曝險（factor，不是人工建的邊）
PATH_TYPES = (*RELATION_TYPES, "factor")


def _in(column: str, values: tuple[str, ...], name: str) -> CheckConstraint:
    quoted = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({quoted})", name=name)


def _direction(column: str = "direction") -> CheckConstraint:
    return CheckConstraint(f"{column} IN (-1, 1)", name=f"{column}_sign")


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# 和 UTCDateTime 寫入的格式一致（微秒 6 位），字串比較才會等於時間比較
UTC_NOW_SQL = text("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))")


def _created_at() -> Mapped[datetime]:
    return mapped_column(UTCDateTime(), server_default=UTC_NOW_SQL, nullable=False)


# ---------- 新聞與事件 ----------


class Article(Base):
    """每則原始新聞。first_seen_at 是系統首次看到的時間；回補資料用 GDELT 收錄時間。"""

    __tablename__ = "articles"
    __table_args__ = (_in("ingest_mode", INGEST_MODES, "ingest_mode"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text, unique=True)
    title: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    lang: Mapped[str | None] = mapped_column(Text)
    body_hash: Mapped[str | None] = mapped_column(Text, index=True)
    ingest_mode: Mapped[str] = mapped_column(Text, server_default="live")
    # RSS 的摘要（純文字）；GDELT 沒有。只給事件抽取用，對外不顯示
    summary: Mapped[str | None] = mapped_column(Text)
    # 標題的文字向量（float32 位元組），事件聚類用；見 embedding.py
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary)


class CalendarEvent(Base):
    """經濟行事曆。indicator 例：US_CPI、FOMC、EARN:NVDA。"""

    __tablename__ = "calendar_events"
    __table_args__ = (
        _in("kind", CALENDAR_KINDS, "kind"),
        UniqueConstraint("indicator", "scheduled_at", name="uq_calendar_events_indicator_time"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scheduled_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    kind: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[str | None] = mapped_column(ForeignKey("entities.id"))
    indicator: Mapped[str] = mapped_column(Text)
    consensus: Mapped[float | None] = mapped_column(Double)
    consensus_source: Mapped[str | None] = mapped_column(Text)
    previous: Mapped[float | None] = mapped_column(Double)
    actual: Mapped[float | None] = mapped_column(Double)
    actual_source: Mapped[str | None] = mapped_column(Text)
    released_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class Event(Base):
    """聚類後的事件，一個事件對多則新聞。"""

    __tablename__ = "events"
    __table_args__ = (
        _in("event_type", EVENT_TYPES, "event_type"),
        _in("surprise_source", SURPRISE_SOURCES, "surprise_source"),
        _in("credibility", CREDIBILITY, "credibility"),
        CheckConstraint("surprise BETWEEN -2 AND 2", name="surprise_range"),
        CheckConstraint("novelty BETWEEN 0 AND 1", name="novelty_range"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_type: Mapped[str] = mapped_column(Text)
    summary_zh: Mapped[str] = mapped_column(Text)
    surprise: Mapped[float] = mapped_column(Double)
    surprise_source: Mapped[str] = mapped_column(Text)
    novelty: Mapped[float] = mapped_column(Double)
    credibility: Mapped[str] = mapped_column(Text)
    first_article_id: Mapped[int] = mapped_column(ForeignKey("articles.id"))
    calendar_event_id: Mapped[int | None] = mapped_column(ForeignKey("calendar_events.id"))
    created_at: Mapped[datetime] = _created_at()


class EventArticle(Base):
    __tablename__ = "event_articles"

    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), primary_key=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id"), primary_key=True)


class EventEntity(Base):
    """事件的實體（spec v0.15）。role：subject 是新聞主角（公司、機構、國家），related 是新聞
    直接提到的其他實體，theme 是事件改變的主題，direction 是主題變數的方向（以 themes.csv 的
    positive_means 為準）。"""

    __tablename__ = "event_entities"
    __table_args__ = (
        _in("role", EVENT_ENTITY_ROLES, "role"),
        CheckConstraint("direction IS NULL OR direction IN (-1, 1)", name="direction_sign"),
    )

    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), primary_key=True)
    entity_id: Mapped[str] = mapped_column(ForeignKey("entities.id"), primary_key=True)
    role: Mapped[str] = mapped_column(Text)
    direction: Mapped[int | None] = mapped_column(SmallInteger)


class Extraction(Base):
    """每則新聞的抽取紀錄（spec v0.15）：LLM 的原始輸出留存備查，也標記這則新聞已處理。

    status = duplicate 的新聞沒有呼叫 LLM，duplicate_of 指向同一則報導先到的那一則；
    event_id 是這則新聞歸入的事件（ok 與 duplicate 才可能有）。
    """

    __tablename__ = "extractions"
    __table_args__ = (
        _in("status", EXTRACTION_STATUSES, "status"),
        _in("input_mode", EXTRACTION_MODES, "input_mode"),
        UniqueConstraint("article_id", "prompt_version", name="uq_extractions_article_prompt"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id"), index=True)
    status: Mapped[str] = mapped_column(Text)
    prompt_version: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    input_mode: Mapped[str] = mapped_column(Text)
    output: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    duplicate_of: Mapped[int | None] = mapped_column(ForeignKey("articles.id"))
    similarity: Mapped[float | None] = mapped_column(Double)
    event_id: Mapped[int | None] = mapped_column(ForeignKey("events.id"), index=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    # 這次呼叫的費用（美元，budget.cost_usd 依當時的價格算）；月預算用它加總
    cost_usd: Mapped[float | None] = mapped_column(Double)
    created_at: Mapped[datetime] = _created_at()


class LlmBatch(Base):
    """送出的 Message Batches（回補新聞的事件抽取，backfill_events.py）。

    article_ids 是這批的新聞；collected_at 為空的是還沒取回的批次，裡面的新聞不重送。
    """

    __tablename__ = "llm_batches"

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # API 的 batch id
    model: Mapped[str] = mapped_column(Text)
    prompt_version: Mapped[str] = mapped_column(Text)
    article_ids: Mapped[list[int]] = mapped_column(JSON)
    submitted_at: Mapped[datetime] = _created_at()
    collected_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    succeeded: Mapped[int | None] = mapped_column(Integer)
    failed: Mapped[int | None] = mapped_column(Integer)  # errored、expired、canceled：之後重送


class PipelineCursor(Base):
    """依時間先後處理的工作做到哪裡：(first_seen_at, article_id) 以前的都處理完了。"""

    __tablename__ = "pipeline_cursors"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime())
    article_id: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = _created_at()


class EventFactor(Base):
    """事件影響的因子，每個事件最多 2 個（上限由應用層檢查）。"""

    __tablename__ = "event_factors"
    __table_args__ = (_direction(),)

    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), primary_key=True)
    factor_id: Mapped[str] = mapped_column(ForeignKey("entities.id"), primary_key=True)
    direction: Mapped[int] = mapped_column(SmallInteger)


# ---------- 實體與知識圖譜 ----------


class Entity(Base):
    """實體字典。id 是人看得懂的穩定代碼（例：NVDA、ai_server、US_RATE），LLM 輸出直接引用。"""

    __tablename__ = "entities"
    __table_args__ = (_in("type", ENTITY_TYPES, "type"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    type: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    aliases: Mapped[list[str]] = mapped_column(JSON, server_default="[]")
    us_ticker: Mapped[str | None] = mapped_column(Text)
    tw_code: Mapped[str | None] = mapped_column(Text, unique=True)


class Relation(Base):
    """知識圖譜的邊。修改時不覆蓋：舊邊填 valid_to，另新增一筆。

    valid_from 是系統得知這條關係的日期（還原 graph_as_of 用）；evidence_from 是公開資料
    最早可查到這條關係的日期，回測的對照組只用 evidence_from 早於事件的邊（spec v0.14）。
    role 是畫面上 path_explain 括號裡的簡短說明（例：AI 伺服器組裝）。
    """

    __tablename__ = "relations"
    __table_args__ = (
        _in("relation_type", RELATION_TYPES, "relation_type"),
        _direction(),
        CheckConstraint("exposure IS NULL OR exposure BETWEEN 0 AND 1", name="exposure_range"),
        CheckConstraint("valid_to IS NULL OR valid_to >= valid_from", name="valid_period"),
        Index("ix_relations_from_valid", "from_id", "valid_from", "valid_to"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    from_id: Mapped[str] = mapped_column(ForeignKey("entities.id"))
    to_id: Mapped[str] = mapped_column(ForeignKey("entities.id"))
    relation_type: Mapped[str] = mapped_column(Text)
    direction: Mapped[int] = mapped_column(SmallInteger)
    weight: Mapped[float] = mapped_column(Double)
    exposure: Mapped[float | None] = mapped_column(Double)
    source_note: Mapped[str] = mapped_column(Text)
    verified_at: Mapped[date] = mapped_column(Date)
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = _created_at()
    evidence_from: Mapped[date | None] = mapped_column(Date)
    role: Mapped[str | None] = mapped_column(Text)


# ---------- 標的與行情 ----------


class Asset(Base):
    """所有標的與市場指標。id 例：tw:2330、idx:SOX、fx:USDTWD、adr:TSM。

    因子的市場代理指標，entity_id 指向該因子（例：idx:SOX → SEMI）。
    """

    __tablename__ = "assets"
    __table_args__ = (_in("asset_type", ASSET_TYPES, "asset_type"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    asset_type: Mapped[str] = mapped_column(Text)
    code: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[str | None] = mapped_column(ForeignKey("entities.id"), index=True)
    market: Mapped[str | None] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(Text)


class Price(Base):
    """日線行情。資料量小（約 200 檔 × 數年），一般資料表即可，不用時序擴充。"""

    __tablename__ = "prices"

    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    open: Mapped[float | None] = mapped_column(Double)
    high: Mapped[float | None] = mapped_column(Double)
    low: Mapped[float | None] = mapped_column(Double)
    close: Mapped[float] = mapped_column(Double)
    volume: Mapped[float | None] = mapped_column(Double)
    adj_close: Mapped[float | None] = mapped_column(Double)


class PriceAdjustment(Base):
    """除權息、減資、變更面額造成的價格基準變動，用來計算 prices.adj_close。

    ex_date 當天起改用新的價格基準：ex_date 以前的收盤價乘上 ref_price / prev_close，
    才能和之後的價格直接比較報酬。數值取交易所公告的參考價，不自己用股利推算。
    """

    __tablename__ = "price_adjustments"
    __table_args__ = (
        _in("kind", ADJUSTMENT_KINDS, "kind"),
        CheckConstraint("prev_close > 0 AND ref_price > 0", name="positive_prices"),
    )

    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), primary_key=True)
    ex_date: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    prev_close: Mapped[float] = mapped_column(Double)
    ref_price: Mapped[float] = mapped_column(Double)
    source: Mapped[str] = mapped_column(Text)


class IndexWeight(Base):
    """個股在大盤指數的市值權重（0–1）。異常報酬用「扣除該股本身的大盤」時需要（spec v0.13）。

    來源是期交所每天公布的加權指數成分股權重；只存股票池裡的個股。
    """

    __tablename__ = "index_weights"
    __table_args__ = (CheckConstraint("weight >= 0 AND weight <= 1", name="weight_range"),)

    index_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), primary_key=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    weight: Mapped[float] = mapped_column(Double)


class FactorExposure(Base):
    """資產對迴歸變數的敏感度。只新增不覆蓋，用 window_end 區分版本。

    model = factor：regressor 是因子的代理指標（assets.entity_id 為該因子）。
    model = baseline：「照抄隔夜」基準，regressor 是隔夜指標（ADR、費城半導體、那斯達克 100），
    被解釋變數是異常報酬。baseline_raw 是同一組指標對原始報酬的係數，只在回測報告對照用。
    """

    __tablename__ = "factor_exposures"
    __table_args__ = (
        _in("model", EXPOSURE_MODELS, "model"),
        UniqueConstraint(
            "asset_id", "regressor_id", "model", "window_end", name="uq_factor_exposures_version"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"))
    regressor_id: Mapped[str] = mapped_column(ForeignKey("assets.id"))
    model: Mapped[str] = mapped_column(Text)
    rho: Mapped[float] = mapped_column(Double)
    beta: Mapped[float] = mapped_column(Double)
    t_stat: Mapped[float] = mapped_column(Double)
    n: Mapped[int] = mapped_column(SmallInteger)
    lag_days: Mapped[int] = mapped_column(SmallInteger)
    window_end: Mapped[date] = mapped_column(Date)
    estimated_at: Mapped[datetime] = _created_at()


class OvernightSnapshot(Base):
    """每天 08:45（台北）抓的隔夜指標最新報價。"""

    __tablename__ = "overnight_snapshots"

    taken_at: Mapped[datetime] = mapped_column(UTCDateTime(), primary_key=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), primary_key=True)
    last_price: Mapped[float] = mapped_column(Double)
    last_trade_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    ref_close: Mapped[float | None] = mapped_column(Double)


# ---------- 外資籌碼（spec「外資籌碼觀察」v0.26） ----------
#
# 涵蓋全市場上市櫃普通股（約 1,900 檔），以股票代號為鍵、不放進 assets：這些資料只用來觀察，
# 不是預測標的，也不進入新聞判斷與回測；股票池以外的個股放進 assets 會讓 tw-prices、係數估計
# 等以 assets 為準的流程跟著變大。股數一律是「股」，畫面再換成張（1,000 股）。


class TwStock(Base):
    """全市場的上市櫃普通股：代號 4 碼、不是 0 開頭（排除 ETF、權證、特別股等）。名稱取最新的。"""

    __tablename__ = "tw_stocks"
    __table_args__ = (_in("market", TW_MARKETS, "market"),)

    code: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    market: Mapped[str] = mapped_column(Text)


class MarketQuote(Base):
    """全市場日行情。ref_price 是當天的參考價（收盤價減交易所公布的漲跌，已扣除除權息），
    日報酬 = close / ref_price − 1，不必另外還原。櫃買中心在除權息當天的漲跌寫「除息」，
    這時 ref_price 是空值，改用前一個交易日公布的 next_ref（次日參考價）。"""

    __tablename__ = "market_quotes"

    date: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    code: Mapped[str] = mapped_column(ForeignKey("tw_stocks.code"), primary_key=True, index=True)
    open: Mapped[float | None] = mapped_column(Double)
    high: Mapped[float | None] = mapped_column(Double)
    low: Mapped[float | None] = mapped_column(Double)
    close: Mapped[float] = mapped_column(Double)
    ref_price: Mapped[float | None] = mapped_column(Double)  # 不比價（例：恢復交易首日）是空值
    next_ref: Mapped[float | None] = mapped_column(Double)  # 次日參考價，只有櫃買中心有
    volume: Mapped[float] = mapped_column(Double)  # 成交股數
    value: Mapped[float] = mapped_column(Double)  # 成交金額（元）


class InstitutionalFlow(Base):
    """三大法人買賣超（股數）。「外資」指外資及陸資，不含外資自營商
    （另外存在 foreign_dealer_net）。"""

    __tablename__ = "inst_flows"

    date: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    code: Mapped[str] = mapped_column(ForeignKey("tw_stocks.code"), primary_key=True, index=True)
    foreign_buy: Mapped[int] = mapped_column(Integer)
    foreign_sell: Mapped[int] = mapped_column(Integer)
    foreign_net: Mapped[int] = mapped_column(Integer)
    foreign_dealer_net: Mapped[int] = mapped_column(Integer)
    trust_net: Mapped[int] = mapped_column(Integer)  # 投信
    dealer_net: Mapped[int] = mapped_column(Integer)  # 自營商（自行買賣＋避險）
    total_net: Mapped[int] = mapped_column(Integer)  # 三大法人合計


class ForeignHolding(Base):
    """外資及陸資持股（比率是 0–1）。"""

    __tablename__ = "foreign_holdings"

    date: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    code: Mapped[str] = mapped_column(ForeignKey("tw_stocks.code"), primary_key=True, index=True)
    shares_issued: Mapped[int] = mapped_column(Integer)
    foreign_shares: Mapped[int] = mapped_column(Integer)
    foreign_ratio: Mapped[float] = mapped_column(Double)
    limit_ratio: Mapped[float | None] = mapped_column(Double)  # 法令投資上限


class ChipFetch(Base):
    """外資籌碼的抓取進度：某個來源、某一天已經抓過（rows = 0 是休市）。中斷後重跑會跳過。"""

    __tablename__ = "chip_fetches"

    source: Mapped[str] = mapped_column(Text, primary_key=True)  # 例：twse_flows、tpex_holdings
    date: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    rows: Mapped[int] = mapped_column(Integer)
    fetched_at: Mapped[datetime] = _created_at()


class FlowAlert(Base):
    """已寄出的布局候選警示：同一檔個股 20 個交易日內只通知一次。"""

    __tablename__ = "flow_alerts"
    __table_args__ = (UniqueConstraint("code", "date", name="uq_flow_alerts_code_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(ForeignKey("tw_stocks.code"))
    date: Mapped[dt.date] = mapped_column(Date)  # 訊號的資料日期
    recipient: Mapped[str] = mapped_column(Text)
    sent_at: Mapped[datetime] = _created_at()


# ---------- 判斷與覆核 ----------


class CalendarScenario(Base):
    """公布前算好的劇本。"""

    __tablename__ = "calendar_scenarios"
    __table_args__ = (_in("scenario", SCENARIOS, "scenario"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    calendar_event_id: Mapped[int] = mapped_column(ForeignKey("calendar_events.id"), index=True)
    scenario: Mapped[str] = mapped_column(Text)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"))
    score: Mapped[float] = mapped_column(Double)
    path_explain: Mapped[str] = mapped_column(Text)
    computed_at: Mapped[datetime] = _created_at()


class Impact(Base):
    """系統對每個標的的判斷。寫入後不再修改（資料庫觸發器強制）。

    同一事件、同一標的、同一 model_version 與 horizon 只有一筆；權重或規則改了，
    model_version 跟著變，新判斷另外寫入，舊判斷保留（spec v0.16）。
    """

    __tablename__ = "impacts"
    __table_args__ = (
        _in("confidence", CONFIDENCE, "confidence"),
        _direction(),
        CheckConstraint("horizon IN (1, 3, 5)", name="horizon_days"),
        Index(
            "uq_impacts_version", "event_id", "asset_id", "model_version", "horizon", unique=True
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), index=True)
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"), index=True)
    score: Mapped[float] = mapped_column(Double)
    direction: Mapped[int] = mapped_column(SmallInteger)
    confidence: Mapped[str] = mapped_column(Text)
    horizon: Mapped[int] = mapped_column(SmallInteger)
    path_explain: Mapped[str] = mapped_column(Text)
    model_version: Mapped[str] = mapped_column(Text)
    graph_as_of: Mapped[datetime] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = _created_at()


class ImpactPath(Base):
    """impact 的每一條路徑（spec v0.16）：圖譜邊或因子曝險各一筆，分數是各路徑貢獻的加總。

    回測與信心度依「事件類型 × 關係類型」（因子曝險再依因子）分組，所以路徑要分開存。
    contribution = 0 是方向規則表為 0 的路徑（只顯示、不計分）。只新增不修改。
    """

    __tablename__ = "impact_paths"
    __table_args__ = (_in("relation_type", PATH_TYPES, "relation_type"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    impact_id: Mapped[int] = mapped_column(ForeignKey("impacts.id"), index=True)
    relation_type: Mapped[str] = mapped_column(Text)
    # 路徑的起點：新聞主角（公司）、主題或因子
    source_id: Mapped[str] = mapped_column(ForeignKey("entities.id"))
    relation_id: Mapped[int | None] = mapped_column(ForeignKey("relations.id"))
    exposure_id: Mapped[int | None] = mapped_column(ForeignKey("factor_exposures.id"))
    contribution: Mapped[float] = mapped_column(Double)
    path_explain: Mapped[str] = mapped_column(Text)


class Alert(Base):
    """已寄出的警示（spec「畫面規劃」5）。

    同一事件、同一標的只通知一次，換 model_version 也不重寄。
    """

    __tablename__ = "alerts"
    __table_args__ = (UniqueConstraint("event_id", "asset_id", name="uq_alerts_event_asset"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"))
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"))
    impact_id: Mapped[int] = mapped_column(ForeignKey("impacts.id"))
    channel: Mapped[str] = mapped_column(Text)  # email
    recipient: Mapped[str] = mapped_column(Text)
    reflection: Mapped[str | None] = mapped_column(Text)  # 寄出時的已反映程度
    sent_at: Mapped[datetime] = _created_at()


class Review(Base):
    """使用者的人工覆核，日後調整權重的標註資料。"""

    __tablename__ = "reviews"
    __table_args__ = (_in("verdict", VERDICTS, "verdict"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    impact_id: Mapped[int] = mapped_column(ForeignKey("impacts.id"), index=True)
    verdict: Mapped[str] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
