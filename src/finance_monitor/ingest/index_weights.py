"""加權指數成分股的市值權重：期交所「臺灣證券交易所發行量加權股價指數成分股暨市值比重」。

頁面只有最新一天（頁尾「資料日期」），沒有歷史，所以每天抓一次累積。異常報酬計算時，
沒有快照的日子用最近的快照依股價與指數漲跌推算（abnormal.py）。只存股票池裡的個股。
"""

import logging
import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import Engine, select
from sqlalchemy.dialects.sqlite import insert

from finance_monitor.db.models import Asset, IndexWeight
from finance_monitor.db.session import write_session
from finance_monitor.ingest.http import ThrottledClient
from finance_monitor.ingest.tw_prices import INDEX_ASSET_IDS, TWSE
from finance_monitor.ingest.tw_sources import FormatError

log = logging.getLogger(__name__)

TAIFEX_WEIGHTS = "https://www.taifex.com.tw/cht/9/futuresQADetail"
TAIEX_ID = INDEX_ASSET_IDS[TWSE]

_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
_DATE = re.compile(r"資料日期[：:]\s*(\d{4})/(\d{1,2})/(\d{1,2})")


@dataclass(frozen=True)
class WeightSnapshot:
    date: date
    weights: dict[str, float]  # 股票代號 → 權重（0–1）


def parse_taiex_weights(html: str) -> WeightSnapshot:
    """表格每列兩組（排名、代號、名稱、權重%），依序取 4 格一組。"""
    m = _DATE.search(html)
    if not m:
        raise FormatError("期交所權重頁找不到「資料日期」")
    day = date(int(m[1]), int(m[2]), int(m[3]))
    cells = [re.sub(r"<[^>]+>|&nbsp;", "", c).strip() for c in _CELL.findall(html)]
    weights: dict[str, float] = {}
    for i in range(0, len(cells) - 3, 4):
        rank, code, _, pct = cells[i : i + 4]
        if not rank or not code:
            continue  # 最後一列右半邊可能是空的
        if not rank.replace(",", "").isdigit() or not pct.endswith("%"):
            raise FormatError(f"期交所權重頁欄位不如預期：{cells[i : i + 4]}")
        weights[code] = float(pct.rstrip("%")) / 100
    if not weights or not 0.95 < sum(weights.values()) < 1.05:
        total = sum(weights.values())
        raise FormatError(f"期交所權重頁解析結果不合理：{len(weights)} 檔，合計 {total}")
    return WeightSnapshot(day, weights)


class TaifexWeightSource:
    def __init__(self, http: ThrottledClient | None = None) -> None:
        self.http = http or ThrottledClient(1.0)

    def fetch(self) -> WeightSnapshot:
        return parse_taiex_weights(self.http.get_text(TAIFEX_WEIGHTS))


def store_snapshot(engine: Engine, snapshot: WeightSnapshot) -> int:
    """寫入股票池裡的上市個股；同一天已經有的不覆蓋。回傳新寫入的筆數。"""
    with write_session(engine) as session, session.begin():
        codes = dict(
            session.execute(
                select(Asset.code, Asset.id).where(
                    Asset.asset_type == "tw_stock", Asset.market == TWSE
                )
            ).all()
        )
        stored = set(
            session.scalars(
                select(IndexWeight.asset_id).where(
                    IndexWeight.index_id == TAIEX_ID, IndexWeight.date == snapshot.date
                )
            )
        )
        rows = [
            {"index_id": TAIEX_ID, "asset_id": codes[c], "date": snapshot.date, "weight": w}
            for c, w in snapshot.weights.items()
            if c in codes and codes[c] not in stored
        ]
        if rows:
            session.execute(insert(IndexWeight), rows)
    missing = sorted(set(codes) - set(snapshot.weights))
    if missing:
        # 創新板等不在加權指數裡的個股，權重視為 0
        log.info("不在加權指數成分股的個股：%s", ", ".join(missing))
    return len(rows)


def update_index_weights(engine: Engine | None = None, source=None) -> tuple[date, int]:
    if engine is None:
        from finance_monitor.db import get_engine

        engine = get_engine()
    snapshot = (source or TaifexWeightSource()).fetch()
    written = store_snapshot(engine, snapshot)
    log.info("加權指數權重 %s：新增 %d 筆", snapshot.date, written)
    return snapshot.date, written
