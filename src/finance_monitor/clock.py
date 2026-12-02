"""時間工具。系統內部一律用 UTC（見 spec「時間戳」），只有顯示與台股交易時段判斷才轉台北時間。"""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")

__all__ = ["TAIPEI", "UTC", "taipei_today", "to_utc", "utc_now"]


def utc_now() -> datetime:
    return datetime.now(UTC)


def taipei_today() -> date:
    """台股的「今天」。台股交易日以台北日期計，不能用 UTC 日期（台北 08:00 前會差一天）。"""
    return datetime.now(TAIPEI).date()


def to_utc(dt: datetime) -> datetime:
    """把帶時區的時間轉成 UTC。不接受沒有時區的時間，避免把台北時間誤當 UTC 存入。"""
    if dt.tzinfo is None:
        raise ValueError("datetime 必須帶時區")
    return dt.astimezone(UTC)
