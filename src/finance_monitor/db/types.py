"""SQLite 沒有帶時區的時間型別，這裡在應用層補上 UTC 的保證。"""

from datetime import UTC, datetime

from sqlalchemy import DateTime
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator[datetime]):
    """存成 UTC 的 ISO 字串（不帶時區），讀出時一律附上 UTC。

    寫入時拒絕沒有時區的時間，避免把台北時間誤當 UTC 存入；帶時區的時間先轉成 UTC。
    同一欄位的字串格式一致，所以資料庫裡可以直接用字串比較時間先後。
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"需要 datetime，收到 {type(value).__name__}")
        if value.tzinfo is None:
            raise ValueError("datetime 必須帶時區")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC)
