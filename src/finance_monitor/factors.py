"""第一版的 9 個因子（spec「因子層」）。因子也是 entities 表的實體（type = factor）。

代碼是固定分類：改動會讓過去的敏感度與回測統計失效，要先和使用者確認。
"""

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from finance_monitor.db.models import Entity

# (代碼, 名稱, 代理指標的 asset_id)
FACTORS: tuple[tuple[str, str, str], ...] = (
    ("US_RATE", "美國利率", "rate:US10Y"),
    ("USD", "美元強弱", "fx:USD_BROAD"),
    ("TWD", "新台幣匯率", "fx:USDTWD"),
    ("OIL", "油價", "cmd:BRENT"),
    ("RISK", "風險偏好", "idx:VIX"),
    ("US_TECH", "美國科技股", "idx:NDX"),
    ("SEMI", "半導體景氣", "idx:SOX"),
    ("CHINA", "中國景氣", "idx:CSI300"),
    ("FREIGHT", "貨櫃運價", "idx:SCFI"),
)
FACTOR_CODES = tuple(code for code, _, _ in FACTORS)

# 代理指標的數值方向和因子相反的：RISK 用 VIX 取負號（VIX 上升 = 風險偏好下降）
PROXY_SIGN = {"RISK": -1}


def sync_factors(session: Session) -> None:
    """把 9 個因子寫入 entities。名稱以這裡為準；不會刪除資料庫裡多出來的實體。"""
    for code, name, _ in FACTORS:
        stmt = insert(Entity).values(id=code, type="factor", name=name, aliases=[])
        session.execute(
            stmt.on_conflict_do_update(index_elements=["id"], set_={"name": stmt.excluded.name})
        )
