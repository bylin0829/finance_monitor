"""時間工具。系統內部一律用 UTC（見 spec「時間戳」），只有顯示與台股交易時段判斷才轉台北時間。"""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")

__all__ = ["TAIPEI", "UTC", "to_utc", "utc_now"]


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_utc(dt: datetime) -> datetime:
    """把帶時區的時間轉成 UTC。不接受沒有時區的時間，避免把台北時間誤當 UTC 存入。"""
    if dt.tzinfo is None:
        raise ValueError("datetime 必須帶時區")
    return dt.astimezone(UTC)
