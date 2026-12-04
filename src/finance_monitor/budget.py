"""Claude API 的月預算（spec v0.21「已決定事項」）。

使用者的 API 額度每期 100 美元、不再加值，花完要等額度重置。重置時間是 LLM_BUDGET_RESET_AT
（例：2026-12-13T10:25:00+08:00），之後每個月同一天同一時間再重置；沒設定時以 UTC 每月 1 日
為準。花費依每次呼叫的 usage 與下面的價格表算好，記在 extractions.cost_usd；這一期的加總，
加上已送出、還沒取回的批次的預估費用，不能超過 LLM_MONTHLY_BUDGET_USD。

- 即時抽取（排程）：這一期的額度用完就不再呼叫，新聞留著不處理。
- 回補抽取：只能用到「預算 − LLM_LIVE_RESERVE_USD」，留一點給即時抽取；用完就停止送批次，
  events-backfill --wait 會等到重置後接著做。

extract-eval 與其他程式的花費不經過資料庫，算不到：要用的話把預算設低一點。
"""

import calendar
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from finance_monitor.clock import TAIPEI, utc_now
from finance_monitor.db.models import Extraction, LlmBatch
from finance_monitor.extraction import Usage

log = logging.getLogger(__name__)

# 每百萬 token 的美元價格：(輸入, 輸出, 快取讀取, 快取寫入)，2026-11 的牌價
PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
}
BATCH_DISCOUNT = 0.5
# 一次抽取的典型用量（2026-12-04 從 7,435 則批次結果量到）：系統提示幾乎全部讀快取
TYPICAL_USAGE = Usage(input_tokens=120, cache_read_tokens=9_700, output_tokens=140)


def _price(model: str | None) -> tuple[float, float, float, float]:
    if model in PRICES:
        return PRICES[model]
    # 不認得的模型用最貴的估，寧可提早停
    log.warning("價格表沒有 %s，用最貴的模型估算費用", model)
    return max(PRICES.values())


def cost_usd(usage: Usage, model: str | None, *, batch: bool = False) -> float:
    p_in, p_out, p_read, p_write = _price(model)
    cost = (
        usage.input_tokens * p_in
        + usage.output_tokens * p_out
        + usage.cache_read_tokens * p_read
        + usage.cache_write_tokens * p_write
    ) / 1e6
    return cost * BATCH_DISCOUNT if batch else cost


def _add_months(t: datetime, months: int) -> datetime:
    index = t.year * 12 + t.month - 1 + months
    year, month = divmod(index, 12)
    day = min(t.day, calendar.monthrange(year, month + 1)[1])
    return t.replace(year=year, month=month + 1, day=day)


def period(
    now: datetime | None = None, anchor: datetime | None = None
) -> tuple[datetime, datetime]:
    """這一期的 [開始, 結束)。anchor 是某一次重置的時間，之後每個月同一天同一時間重置
    （沒有那一天的月份用月底）；沒有 anchor 時用 UTC 每月 1 日。"""
    now = (now or utc_now()).astimezone(UTC)
    if anchor is None:
        anchor = datetime(2000, 1, 1, tzinfo=UTC)
    if anchor.tzinfo is None:
        raise ValueError("LLM_BUDGET_RESET_AT 要帶時區，例如 2026-12-13T10:25:00+08:00")
    months = (now.year - anchor.year) * 12 + now.month - anchor.month
    start = _add_months(anchor, months)
    while start > now:
        months -= 1
        start = _add_months(anchor, months)
    while _add_months(anchor, months + 1) <= now:
        months += 1
        start = _add_months(anchor, months)
    return start.astimezone(UTC), _add_months(anchor, months + 1).astimezone(UTC)


def spent(engine: Engine, since: datetime) -> float:
    """since 之後花掉的（extractions.cost_usd 加總）。"""
    with Session(engine) as session:
        total = session.scalar(
            select(func.sum(Extraction.cost_usd)).where(Extraction.created_at >= since)
        )
    return float(total or 0.0)


def in_flight_requests(engine: Engine) -> int:
    with Session(engine) as session:
        ids: set[int] = set()
        for article_ids in session.scalars(
            select(LlmBatch.article_ids).where(LlmBatch.collected_at.is_(None))
        ):
            ids.update(article_ids)
    return len(ids)


def batch_request_cost(model: str) -> float:
    """一則批次請求的預估費用。"""
    return cost_usd(TYPICAL_USAGE, model, batch=True)


@dataclass(frozen=True)
class BudgetStatus:
    limit: float
    spent: float  # 這一期已取回的
    reserved: float  # 已送出、還沒取回的批次（預估）
    live_reserve: float
    resets_at: datetime

    @property
    def remaining(self) -> float:
        return self.limit - self.spent - self.reserved

    @property
    def backfill_remaining(self) -> float:
        return self.remaining - self.live_reserve

    def describe(self) -> str:
        return (
            f"API 預算 {self.limit:.2f} 美元"
            f"（{self.resets_at.astimezone(TAIPEI):%m-%d %H:%M} 重置）："
            f"已用 {self.spent:.2f}、批次中預估 "
            f"{self.reserved:.2f}、剩 {self.remaining:.2f}"
            f"（其中 {self.live_reserve:.2f} 留給即時抽取）"
        )


@dataclass(frozen=True)
class Budget:
    limit: float
    live_reserve: float = 10.0
    reset_anchor: datetime | None = None

    @classmethod
    def from_settings(cls) -> "Budget | None":
        from finance_monitor.config import get_settings

        settings = get_settings()
        if settings.llm_monthly_budget_usd is None:
            return None
        return cls(
            settings.llm_monthly_budget_usd,
            settings.llm_live_reserve_usd,
            settings.llm_budget_reset_at,
        )

    def status(self, engine: Engine, model: str, now: datetime | None = None) -> BudgetStatus:
        start, end = period(now, self.reset_anchor)
        reserved = in_flight_requests(engine) * batch_request_cost(model)
        return BudgetStatus(self.limit, spent(engine, start), reserved, self.live_reserve, end)

    def backfill_requests(self, engine: Engine, model: str, now: datetime | None = None) -> int:
        """這個月還能送進批次的則數。"""
        left = self.status(engine, model, now).backfill_remaining
        return max(0, int(left / batch_request_cost(model)))

    def live_allowed(self, engine: Engine, model: str, now: datetime | None = None) -> bool:
        return self.status(engine, model, now).remaining > 0


__all__ = [
    "PRICES",
    "Budget",
    "BudgetStatus",
    "batch_request_cost",
    "cost_usd",
    "period",
    "spent",
]
