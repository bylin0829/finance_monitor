"""歷史回測（spec「驗證方法」、里程碑 4）：事件的判斷 vs 之後的異常報酬，並和「照抄隔夜」基準比較。

樣本：每個事件 × 受影響的標的 × 路徑組。路徑組是關係類型（因子曝險再依因子細分，例：
factor:US_RATE）；同一事件、同一標的、同一組的路徑先加總，方向取加總的正負號。另外每個
事件 × 標的也有一筆 total（impact 的總分），看整體命中率。

時間對齊（spec「台股特有的時間對齊」）：
- 事件時間是第一則新聞的 first_seen_at（回補的新聞是 GDELT 收錄時間）。
- 台股 13:30 收盤後與 09:00 開盤前的新聞，反應日 t 是下一個（或當天的）台股交易日；
  盤中（09:00–13:30）的新聞反應日是當天，標記為 intraday，和盤後新聞分開統計。
- 1 日報酬是 t 的報酬（t−1 收盤到 t 收盤，開盤跳空也算在內）；3、5 日是 t 起的累積異常報酬。
- 開盤後漂移：t 的開盤到第 3、第 5 個交易日收盤的累積異常報酬（abnormal.py 的 AR_oc）。
- 新聞時間分三組：美股收盤前出現（反應日開盤前的最後一次美股收盤之前）、美股收盤後到台股
  開盤前、台股盤中。美股交易日取那斯達克 100 有行情的日子，收盤是紐約 16:00。

淨方向（spec v0.22）：一天幾百個事件，因子路徑又會打到大多數個股，同一檔個股同一個反應日幾乎
都有好幾個事件，原本「重疊就不列入」的規則會刪掉幾乎所有樣本。所以統計的單位改成「個股 ×
反應日」：
- 淨分數：同一檔個股、同一個反應日所有非盤中事件的 total 加總，淨方向取正負號（Sample.net）。
- 整體：每個個股 × 反應日一筆，方向是淨方向（主要統計）。
- 依新聞時間：每個個股 × 反應日 × 新聞時間分組一筆，方向是這個分組內 total 加總的正負號。
- 事件類型 × 路徑組：同一個個股 × 反應日、同一事件類型、同一組的分數先加總成一筆，只取方向
  和當天淨方向一致的（盤中不列入）。
加總為 0 的不列。overlap 仍標出同一天有兩個以上事件的樣本，只作資訊（網站另外標示）。

命中：預測方向 × 報酬 > 0（報酬剛好為 0 算沒中）。「照抄隔夜」基準（baseline.py）用事件當時
已估好的版本，預測反應日 t 的異常報酬方向；baseline_raw 對原始報酬，只作對照。
系統與基準一律在同一批樣本上比較：只用有 1 日異常報酬且有基準預測的個股 × 反應日。

信心度分級（spec「信心度分級」v0.23）：同一天的因子事件會讓幾十檔個股一起漲跌，幾百筆樣本
可能只來自幾天，所以除了樣本數與命中率，也要看不同反應日的天數與逐日命中率（每天先算當天
的命中率，再對天數平均，每天的權重相同）：
- 高 = 樣本 ≥ 30、天數 ≥ 30，命中率與逐日命中率都 ≥ 60%，且都不低於同組基準（基準也用同樣的
  兩種算法）；
- 中 = 樣本 ≥ 15、天數 ≥ 15，命中率與逐日命中率都 ≥ 55%；
- 其餘為低。樣本或天數不足 15 的組列在報告裡，留到上線後累積。

隨機基準（v0.24）：系統七成以上的判斷是看空，而異常報酬為負的日子也過半，光是「一律看空」就有
53% 左右。所以每一組另外算「同樣的看多／看空比例、和實際漲跌隨機配對」的期望命中率
（Stats.chance）= 看多比例 × 異常報酬為正的比例 + 看空比例 × 異常報酬為負的比例。60%、55% 的
門檻原本是比擲銅板的 50% 高 10、5 個百分點，現在也要比隨機基準高這麼多：高 = 命中率 − 隨機基準
≥ 10 個百分點，中 ≥ 5 個百分點。

期間：事件依時間切成前 70%（校正期，之後調整權重只能用這段）與後 30%（驗證期），
報告分開列出兩段的命中率。

圖譜：回補的事件發生時圖譜還不存在，所以用現行圖譜（current，命中率可能偏高），並另外跑
一次只用 evidence_from 早於事件的邊（evidence）當對照組。
"""

import csv
import logging
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from finance_monitor.abnormal import StockReturns, load_abnormal_returns
from finance_monitor.baseline import MODEL, RAW_MODEL, BaselinePrediction, predict_from
from finance_monitor.clock import TAIPEI, to_utc, utc_now
from finance_monitor.config import ROOT
from finance_monitor.db.models import Article, Asset, Event, FactorExposure
from finance_monitor.exposures import CALENDAR_ASSET, factor_changes, load_series, usable_window_end
from finance_monitor.impacts import (
    AssetImpact,
    EventInput,
    compute_impacts,
    load_event,
    model_version,
)

log = logging.getLogger(__name__)

HORIZONS = (1, 3, 5)
DRIFT_HORIZONS = (3, 5)
TW_OPEN, TW_CLOSE = time(9, 0), time(13, 30)
NEW_YORK = ZoneInfo("America/New_York")
US_CLOSE = time(16, 0)
US_CALENDAR_ASSET = "idx:NDX"
BUCKETS = ("before_us_close", "after_us_close", "intraday")
BUCKET_NAMES = {
    "before_us_close": "美股收盤前",
    "after_us_close": "美股收盤後到台股開盤前",
    "intraday": "台股盤中",
}
TOTAL = "total"  # 每個事件 × 標的的總分
CALIBRATION_SHARE = 0.7
HIGH_MIN_N, HIGH_MIN_DAYS, HIGH_MIN_HIT = 30, 30, 0.60
MEDIUM_MIN_N, MEDIUM_MIN_DAYS, MEDIUM_MIN_HIT = 15, 15, 0.55
HIGH_MIN_LIFT, MEDIUM_MIN_LIFT = 0.10, 0.05  # 命中率要比隨機基準高這麼多
CONFIDENCE_NAMES = {"high": "高", "medium": "中", "low": "低"}
REPORT_DIR = ROOT / "eval" / "backtest"


# ---------- 時間對齊 ----------


def us_closes_from(dates: list[date]) -> list[datetime]:
    return [datetime.combine(d, US_CLOSE, NEW_YORK) for d in dates]


def reaction_day(
    as_of: datetime, tw_dates: list[date], us_closes: list[datetime]
) -> tuple[int, str] | None:
    """(反應日在 tw_dates 的位置, 新聞時間分組)。tw_dates 之後才反應的回傳 None。"""
    local = to_utc(as_of).astimezone(TAIPEI)
    day, clock = local.date(), local.time()
    i = bisect_left(tw_dates, day)
    intraday = False
    if i < len(tw_dates) and tw_dates[i] == day:
        if clock >= TW_CLOSE:
            i += 1
        elif clock >= TW_OPEN:
            intraday = True
    if i >= len(tw_dates):
        return None
    if intraday:
        return i, "intraday"
    tw_open = datetime.combine(tw_dates[i], TW_OPEN, TAIPEI)
    k = bisect_left(us_closes, tw_open) - 1
    if k >= 0 and as_of < us_closes[k]:
        return i, "before_us_close"
    return i, "after_us_close"


def cumulative(series: list[float | None], start: int, days: int) -> float | None:
    """series[start] 起 days 天的總和；有任何一天缺資料（停牌）或超出範圍就是 None。"""
    window = series[start : start + days]
    if len(window) < days or any(v is None for v in window):
        return None
    return sum(window)  # type: ignore[arg-type]


def drift(
    open_ar: list[float | None], ar: list[float | None], start: int, days: int
) -> float | None:
    """開盤後漂移：反應日開盤到第 days 個交易日收盤的累積異常報酬。"""
    first = open_ar[start] if start < len(open_ar) else None
    rest = cumulative(ar, start + 1, days - 1) if days > 1 else 0.0
    if first is None or rest is None:
        return None
    return first + rest


@dataclass(frozen=True)
class Evidence:
    """信心度分級用的數字：樣本數、天數，逐筆與逐日的系統、基準命中率，以及隨機基準。"""

    n: int
    days: int
    hit: float | None
    baseline_hit: float | None
    day_hit: float | None
    day_baseline_hit: float | None
    chance: float | None

    @property
    def lift(self) -> float | None:
        """命中率比隨機基準高多少。"""
        return None if self.hit is None or self.chance is None else self.hit - self.chance


def _beats(rate: float | None, baseline: float | None) -> bool:
    return rate is not None and baseline is not None and rate >= baseline


def confidence_level(e: Evidence) -> str:
    lift = e.lift
    if e.hit is None or e.day_hit is None or lift is None:
        return "low"
    lift = round(lift, 10)
    if (
        e.n >= HIGH_MIN_N
        and e.days >= HIGH_MIN_DAYS
        and min(e.hit, e.day_hit) >= HIGH_MIN_HIT
        and lift >= HIGH_MIN_LIFT
        and _beats(e.hit, e.baseline_hit)
        and _beats(e.day_hit, e.day_baseline_hit)
    ):
        return "high"
    if (
        e.n >= MEDIUM_MIN_N
        and e.days >= MEDIUM_MIN_DAYS
        and min(e.hit, e.day_hit) >= MEDIUM_MIN_HIT
        and lift >= MEDIUM_MIN_LIFT
    ):
        return "medium"
    return "low"


# ---------- 樣本 ----------


@dataclass
class Sample:
    event_id: int
    event_type: str
    as_of: datetime
    bucket: str
    day: date  # 反應日
    asset_id: str
    group: str  # 關係類型、factor:因子代碼，或 total
    direction: int
    value: float  # 這一組的分數加總
    car: dict[int, float | None]
    drift: dict[int, float | None]
    raw: float | None  # 反應日的原始報酬
    baseline: int  # 基準預測的方向，0 = 沒有預測
    baseline_raw: int
    overlap: bool = False  # 同一個反應日還有別的事件影響這檔個股（只作資訊）
    net: int = 0  # 這檔個股這個反應日所有非盤中事件 total 加總的方向
    period: str = ""  # calibration／validation

    def hit(self, value: float | None) -> bool:
        return value is not None and self.direction * value > 0


@dataclass
class MarketData:
    tw_dates: list[date]
    us_closes: list[datetime]
    stocks: StockReturns
    changes: dict[str, list[float | None]]  # 隔夜指標，對齊到台股交易日


class BaselineBook:
    """依版本快取的基準係數：(model, window_end) → asset_id → 係數。"""

    def __init__(self, session: Session) -> None:
        self.session = session
        self._versions: dict[tuple[str, date], date | None] = {}
        self._coefs: dict[tuple[str, date], dict[str, list[FactorExposure]]] = {}

    def coefs(self, model: str, asset_id: str, as_of: datetime) -> list[FactorExposure]:
        key = (model, to_utc(as_of).astimezone(TAIPEI).date())
        if key not in self._versions:
            self._versions[key] = usable_window_end(self.session, model, as_of)
        window_end = self._versions[key]
        if window_end is None:
            return []
        if (model, window_end) not in self._coefs:
            book: dict[str, list[FactorExposure]] = defaultdict(list)
            for e in self.session.scalars(
                select(FactorExposure).where(
                    FactorExposure.model == model, FactorExposure.window_end == window_end
                )
            ):
                book[e.asset_id].append(e)
            self._coefs[(model, window_end)] = book
        return self._coefs[(model, window_end)].get(asset_id, [])

    def predict(
        self, model: str, asset_id: str, as_of: datetime, changes: dict[str, float]
    ) -> BaselinePrediction | None:
        return predict_from(self.coefs(model, asset_id, as_of), changes)


def _sign(value: float) -> int:
    return (value > 0) - (value < 0)


def load_market(session: Session, asset_ids: set[str] | None = None) -> MarketData:
    """回測需要的行情：台股交易日、美股收盤時間、個股的異常報酬與隔夜指標變動。
    asset_ids 為 None 時載入所有台股個股；網站只載入用得到的幾檔（見 api/market.py）。"""
    series = load_series(session, [CALENDAR_ASSET, US_CALENDAR_ASSET])
    tw_dates = [d for d, _ in series.get(CALENDAR_ASSET, [])]
    if not tw_dates:
        raise RuntimeError(f"{CALENDAR_ASSET} 沒有行情，先回補台股行情")
    us_closes = us_closes_from([d for d, _ in series.get(US_CALENDAR_ASSET, [])])
    stmt = select(Asset.id, Asset.market).where(Asset.asset_type == "tw_stock")
    if asset_ids is not None:
        stmt = stmt.where(Asset.id.in_(asset_ids))
    markets = dict(session.execute(stmt).all())
    stocks = load_abnormal_returns(session, markets, tw_dates, with_open=True)
    regressors = list(
        session.scalars(
            select(FactorExposure.regressor_id)
            .where(FactorExposure.model.in_((MODEL, RAW_MODEL)))
            .distinct()
        )
    )
    levels = load_series(session, regressors)
    changes = {
        r: factor_changes(levels[r], tw_dates, lagged=True, diff=False)
        for r in regressors
        if levels.get(r)
    }
    return MarketData(tw_dates, us_closes, stocks, changes)


def event_groups(impacts) -> list[tuple[str, str, float]]:
    """(asset_id, 組, 分數)：每個標的的總分，加上各路徑組的加總（加總為 0 的組不列）。"""
    rows = []
    for item in impacts:
        rows.append((item.asset_id, TOTAL, item.score))
        sums: dict[str, float] = defaultdict(float)
        for p in item.paths:
            group = f"factor:{p.source_id}" if p.relation_type == "factor" else p.relation_type
            sums[group] += p.contribution
        rows.extend((item.asset_id, g, v) for g, v in sorted(sums.items()) if round(v, 10) != 0)
    return rows


def _net_sign(value: float) -> int:
    return _sign(round(value, 10))


def _mark_day(day_samples: list[Sample]) -> list[Sample]:
    """同一個反應日的樣本：標出重疊（兩個以上的事件）與淨方向（非盤中 total 的加總）。"""
    events_on: dict[str, set[int]] = defaultdict(set)
    net: dict[str, float] = defaultdict(float)
    for s in day_samples:
        events_on[s.asset_id].add(s.event_id)
        if s.group == TOTAL and s.bucket != "intraday":
            net[s.asset_id] += s.value
    for s in day_samples:
        s.overlap = len(events_on[s.asset_id]) > 1
        s.net = _net_sign(net.get(s.asset_id, 0.0))
    return day_samples


class SampleBuilder:
    """依事件時間先後產生樣本。反應日隨事件時間單調不減，所以一次只留一個反應日的樣本
    （標記重疊與淨方向用），幾十萬個事件也不會全部放在記憶體裡。"""

    def __init__(
        self,
        session: Session,
        market: MarketData,
        impacts_of: Callable[[int, EventInput], list[AssetImpact]],
        cutoff: datetime | None,
    ) -> None:
        self.market = market
        self.impacts_of = impacts_of
        self.cutoff = cutoff
        self.book = BaselineBook(session)
        self.events_with_impacts = 0

    def samples(self, events: Iterable[tuple[int, EventInput]]) -> Iterator[Sample]:
        market = self.market
        buffer: list[Sample] = []
        for event_id, event in events:
            aligned = reaction_day(event.as_of, market.tw_dates, market.us_closes)
            if aligned is None:
                continue
            t, bucket = aligned
            if buffer and buffer[-1].day != market.tw_dates[t]:
                yield from _mark_day(buffer)
                buffer = []
            impacts = self.impacts_of(event_id, event)
            self.events_with_impacts += bool(impacts)
            buffer.extend(self._event_samples(event_id, event, t, bucket, impacts))
        yield from _mark_day(buffer)

    def _event_samples(
        self, event_id: int, event: EventInput, t: int, bucket: str, impacts: list[AssetImpact]
    ) -> list[Sample]:
        market = self.market
        overnight = {r: v[t] for r, v in market.changes.items() if t < len(v) and v[t] is not None}
        period = "calibration" if self.cutoff is None or event.as_of < self.cutoff else "validation"
        predictions: dict[str, tuple[int, int]] = {}
        samples = []
        for asset_id, group, value in event_groups(impacts):
            ar = market.stocks.abnormal.get(asset_id)
            if ar is None:
                continue
            if asset_id not in predictions:
                base = self.book.predict(MODEL, asset_id, event.as_of, overnight)
                raw = self.book.predict(RAW_MODEL, asset_id, event.as_of, overnight)
                predictions[asset_id] = (
                    _sign(base.implied) if base else 0,
                    _sign(raw.implied) if raw else 0,
                )
            open_ar = market.stocks.open_abnormal.get(asset_id, [])
            samples.append(
                Sample(
                    event_id=event_id,
                    event_type=event.event_type,
                    as_of=event.as_of,
                    bucket=bucket,
                    day=market.tw_dates[t],
                    asset_id=asset_id,
                    group=group,
                    direction=_sign(value),
                    value=round(value, 4),
                    car={h: cumulative(ar, t, h) for h in HORIZONS},
                    drift={h: drift(open_ar, ar, t, h) for h in DRIFT_HORIZONS},
                    raw=market.stocks.returns[asset_id][t],
                    baseline=predictions[asset_id][0],
                    baseline_raw=predictions[asset_id][1],
                    period=period,
                )
            )
        return samples


def build_samples(
    session: Session,
    events: list[tuple[int, EventInput]],
    impacts_by_event: dict[int, list[AssetImpact]],
    market: MarketData,
    cutoff: datetime | None,
) -> list[Sample]:
    """測試與小量資料用：事件的判斷已經算好（impacts_by_event）。"""
    builder = SampleBuilder(
        session, market, lambda event_id, _: impacts_by_event.get(event_id, []), cutoff
    )
    return list(builder.samples(events))


# ---------- 統計 ----------


@dataclass
class Rate:
    n: int = 0
    hits: int = 0

    def add(self, hit: bool) -> None:
        self.n += 1
        self.hits += hit

    @property
    def rate(self) -> float | None:
        return self.hits / self.n if self.n else None


@dataclass
class Stats:
    """一組樣本的命中率。system 與 baseline 是同一批樣本（主要比較）。"""

    system: Rate = field(default_factory=Rate)
    baseline: Rate = field(default_factory=Rate)
    car3: Rate = field(default_factory=Rate)
    car5: Rate = field(default_factory=Rate)
    drift3: Rate = field(default_factory=Rate)
    drift5: Rate = field(default_factory=Rate)
    raw_baseline: Rate = field(default_factory=Rate)  # baseline_raw 對原始報酬
    raw_system: Rate = field(default_factory=Rate)  # 系統的方向對原始報酬（和 raw_baseline 同一批）
    calibration: Rate = field(default_factory=Rate)
    validation: Rate = field(default_factory=Rate)
    by_day: dict[date, tuple[Rate, Rate]] = field(default_factory=dict)  # 反應日 → (系統, 基準)
    longs: int = 0  # 系統看多的筆數
    ups: int = 0  # 1 日異常報酬為正的筆數
    downs: int = 0  # 為負的筆數（剛好為 0 的兩邊都不算）

    def add(self, s: Sample) -> None:
        car1: float = s.car[1]  # type: ignore[assignment]
        hit, base = s.hit(car1), s.baseline * car1 > 0
        self.system.add(hit)
        self.baseline.add(base)
        self.longs += s.direction > 0
        self.ups += car1 > 0
        self.downs += car1 < 0
        day = self.by_day.setdefault(s.day, (Rate(), Rate()))
        day[0].add(hit)
        day[1].add(base)
        if s.car[3] is not None:
            self.car3.add(s.hit(s.car[3]))
        if s.car[5] is not None:
            self.car5.add(s.hit(s.car[5]))
        if s.drift[3] is not None:
            self.drift3.add(s.hit(s.drift[3]))
        if s.drift[5] is not None:
            self.drift5.add(s.hit(s.drift[5]))
        if s.baseline_raw and s.raw is not None:
            self.raw_baseline.add(s.baseline_raw * s.raw > 0)
            self.raw_system.add(s.direction * s.raw > 0)
        (self.calibration if s.period == "calibration" else self.validation).add(s.hit(s.car[1]))

    @property
    def days(self) -> int:
        return len(self.by_day)

    def _day_rate(self, which: int) -> float | None:
        if not self.by_day:
            return None
        return sum(rates[which].rate for rates in self.by_day.values()) / len(self.by_day)  # type: ignore[misc]

    @property
    def day_hit(self) -> float | None:
        """逐日命中率：每天先算當天的命中率，再對天數平均。"""
        return self._day_rate(0)

    @property
    def day_baseline_hit(self) -> float | None:
        return self._day_rate(1)

    @property
    def long_share(self) -> float | None:
        return self.longs / self.system.n if self.system.n else None

    @property
    def chance(self) -> float | None:
        """隨機基準：同樣的看多／看空比例、和實際漲跌隨機配對時的期望命中率。"""
        n = self.system.n
        if not n:
            return None
        long = self.longs / n
        return long * self.ups / n + (1 - long) * self.downs / n

    @property
    def evidence(self) -> Evidence:
        return Evidence(
            n=self.system.n,
            days=self.days,
            hit=self.system.rate,
            baseline_hit=self.baseline.rate,
            day_hit=self.day_hit,
            day_baseline_hit=self.day_baseline_hit,
            chance=self.chance,
        )

    @property
    def confidence(self) -> str:
        return confidence_level(self.evidence)


def comparable(s: Sample) -> bool:
    """能和基準在同一批樣本上比較：有 1 日異常報酬、有基準預測。"""
    return s.car[1] is not None and s.baseline != 0


def merge(samples: list[Sample]) -> Sample:
    """同一檔個股、同一個反應日的幾筆樣本合成一筆：分數加總，方向取加總的正負號。
    報酬與基準是個股 × 反應日的值，各筆相同，取第一筆的。"""
    first = samples[0]
    value = sum(s.value for s in samples)
    return replace(first, value=round(value, 4), direction=_net_sign(value))


@dataclass
class Tally:
    """邊產生樣本邊累計（樣本要依反應日先後進來，一天結束才合併計算）。
    overall：每個個股 × 反應日一筆，方向是淨方向（非盤中）；
    buckets：每個個股 × 反應日 × 新聞時間分組一筆（total 加總）；
    groups：(事件類型, 路徑組) → 統計，同一個個股 × 反應日的同組樣本加總成一筆，只取方向和
    淨方向一致的，不含盤中。"""

    overall: Stats = field(default_factory=Stats)
    groups: dict[tuple[str, str], Stats] = field(default_factory=lambda: defaultdict(Stats))
    buckets: dict[str, Stats] = field(default_factory=lambda: {b: Stats() for b in BUCKETS})
    samples: int = 0
    overlaps: int = 0
    _day: date | None = None
    _buffer: list[Sample] = field(default_factory=list)

    def add(self, s: Sample) -> None:
        self.samples += 1
        self.overlaps += s.overlap
        if self._day is not None and s.day != self._day:
            self.finish()
        self._day = s.day
        if comparable(s):
            self._buffer.append(s)

    def finish(self) -> None:
        """算完目前這一天（最後一筆樣本之後要呼叫）。"""
        overall: dict[str, list[Sample]] = defaultdict(list)
        buckets: dict[tuple[str, str], list[Sample]] = defaultdict(list)
        groups: dict[tuple[str, str, str], list[Sample]] = defaultdict(list)
        for s in self._buffer:
            if s.group == TOTAL:
                buckets[(s.asset_id, s.bucket)].append(s)
            if s.bucket == "intraday":
                continue
            if s.group == TOTAL:
                overall[s.asset_id].append(s)
            groups[(s.asset_id, s.event_type, s.group)].append(s)
        for ss in overall.values():
            if ss[0].net:
                self.overall.add(replace(merge(ss), direction=ss[0].net))
        for (_, bucket), ss in buckets.items():
            unit = merge(ss)
            if unit.direction:
                self.buckets[bucket].add(unit)
        for (_, event_type, group), ss in groups.items():
            unit = merge(ss)
            if unit.direction and unit.direction == unit.net:
                self.groups[(event_type, group)].add(unit)
        self._buffer = []
        self._day = None


def tally_samples(samples: Iterable[Sample]) -> Tally:
    tally = Tally()
    for s in samples:
        tally.add(s)
    tally.finish()
    return tally


def group_stats(samples: Iterable[Sample]) -> dict[tuple[str, str], Stats]:
    return dict(sorted(tally_samples(samples).groups.items()))


def bucket_stats(samples: Iterable[Sample]) -> dict[str, Stats]:
    return tally_samples(samples).buckets


# ---------- 執行與報告 ----------


@dataclass
class BacktestResult:
    graph: str
    overall: Stats
    groups: dict[tuple[str, str], Stats]
    buckets: dict[str, Stats]
    samples: int
    overlaps: int
    events_with_impacts: int


@dataclass
class Backtest:
    ingest_mode: str
    model_version: str
    events: int
    start: datetime | None
    end: datetime | None
    cutoff: datetime | None
    results: list[BacktestResult]


def load_events(
    session: Session, ingest_mode: str, start: datetime | None, end: datetime | None
) -> list[tuple[int, EventInput]]:
    stmt = (
        select(Event.id)
        .join(Article, Article.id == Event.first_article_id)
        .where(Article.ingest_mode == ingest_mode)
        .order_by(Article.first_seen_at, Event.id)
    )
    if start is not None:
        stmt = stmt.where(Article.first_seen_at >= start)
    if end is not None:
        stmt = stmt.where(Article.first_seen_at < end)
    return [(event_id, load_event(session, event_id)) for event_id in session.scalars(stmt)]


def run_backtest(
    engine: Engine,
    *,
    ingest_mode: str = "backfill",
    start: datetime | None = None,
    end: datetime | None = None,
    graphs: tuple[str, ...] = ("current", "evidence"),
    sink: Callable[[str, Sample], None] | None = None,
) -> Backtest:
    """回測 ingest_mode 的事件。sink 收到每一筆樣本（例：寫 samples.csv），樣本本身不保留。"""
    results = []
    with Session(engine) as session:
        events = load_events(session, ingest_mode, start, end)
        cutoff = None
        if events:
            first, last = events[0][1].as_of, events[-1][1].as_of
            cutoff = first + (last - first) * CALIBRATION_SHARE
            market = load_market(session)
        for graph in graphs if events else ():
            builder = SampleBuilder(
                session,
                market,
                lambda _, e, g=graph: compute_impacts(session, e, graph=g),
                cutoff,
            )
            tally = Tally()
            for sample in builder.samples(events):
                tally.add(sample)
                if sink:
                    sink(graph, sample)
            tally.finish()
            results.append(
                BacktestResult(
                    graph=graph,
                    overall=tally.overall,
                    groups=dict(sorted(tally.groups.items())),
                    buckets=tally.buckets,
                    samples=tally.samples,
                    overlaps=tally.overlaps,
                    events_with_impacts=builder.events_with_impacts,
                )
            )
            log.info("回測（%s）：%d 筆樣本", graph, tally.samples)
    log.info("回測：%d 個事件（%s）", len(events), ingest_mode)
    return Backtest(
        ingest_mode=ingest_mode,
        model_version=model_version(),
        events=len(events),
        start=events[0][1].as_of if events else None,
        end=events[-1][1].as_of if events else None,
        cutoff=cutoff,
        results=results,
    )


def _pct(rate: float | None) -> str:
    return "—" if rate is None else f"{rate:.0%}"


def _pct1(rate: float | None) -> str:
    return "—" if rate is None else f"{rate:.1%}"


def _rate(r: Rate) -> str:
    return "—" if not r.n else f"{r.rate:.0%}（{r.n}）"


def _time(value: datetime | None) -> str:
    return "—" if value is None else f"{to_utc(value).astimezone(TAIPEI):%Y-%m-%d %H:%M}"


def _overall_row(st: Stats) -> str:
    return (
        f"| {st.system.n} | {_pct1(st.system.rate)} | {_pct1(st.baseline.rate)} | "
        f"{_pct1(st.chance)} | {_pct(st.long_share)} | {_rate(st.car3)} | {_rate(st.car5)} | "
        f"{_rate(st.drift5)} | {_rate(st.calibration)} | "
        f"{_rate(st.validation)} | {_rate(st.raw_system)} | {_rate(st.raw_baseline)} |"
    )


def render_report(bt: Backtest) -> str:
    lines = [
        f"# 回測報告（{bt.ingest_mode}）",
        "",
        f"- 執行時間：{_time(utc_now())}（台北）",
        f"- model_version：{bt.model_version}",
        f"- 事件：{bt.events} 個，{_time(bt.start)} ～ {_time(bt.end)}",
        f"- 校正期／驗證期分界（前 70% ／後 30%）：{_time(bt.cutoff)}",
        "- 命中率是 1 日異常報酬的方向命中率，括號是樣本數；系統與基準是同一批樣本"
        "（有 1 日異常報酬與基準預測的個股 × 反應日）。",
        "- 統計單位是個股 × 反應日：同一天影響同一檔個股的事件分數先加總，淨方向取正負號"
        "（v0.22）。事件類型 × 路徑組只取方向和當天淨方向一致的。",
        "- 基準：「照抄隔夜」對異常報酬（baseline）；原始報酬基準（baseline_raw 對原始報酬）"
        "與系統對原始報酬（系統的方向 × 原始報酬，系統預測的是異常報酬）只作對照。",
        "- 漂移是反應日開盤到第 N 個交易日收盤的累積異常報酬。",
        "- 隨機基準：同樣的看多／看空比例、和實際漲跌隨機配對時的期望命中率（v0.24）。命中率要比"
        "它高才算有判斷力；信心度「高」要高 10 個百分點、「中」要高 5 個百分點。",
        "",
    ]
    for result in bt.results:
        title = {
            "current": "現行圖譜（使用今天的知識圖譜，命中率可能偏高）",
            "evidence": "對照組：只用 evidence_from 早於事件的邊",
        }.get(result.graph, result.graph)
        lines += [
            f"## {title}",
            "",
            f"有判斷的事件：{result.events_with_impacts} 個；樣本 {result.samples} 筆"
            f"（同一天還有別的事件的 {result.overlaps} 筆）。",
            "",
            "### 整體（每個個股 × 反應日一筆，淨方向，不含盤中）",
            "",
            "| 樣本 | 系統 | 基準 | 隨機基準 | 看多比例 | 3 日 | 5 日 | 5 日漂移 | 校正期 "
            "| 驗證期 | 系統對原始報酬 | 原始報酬基準 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            _overall_row(result.overall),
            "",
            "### 依新聞時間（每個個股 × 反應日 × 新聞時間一筆）",
            "",
            "| 新聞時間 | 系統 | 基準 | 隨機基準 | 5 日漂移 | 系統對原始報酬 | 原始報酬基準 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for bucket, st in result.buckets.items():
            lines.append(
                f"| {BUCKET_NAMES[bucket]} | {_rate(st.system)} | {_pct(st.baseline.rate)} | "
                f"{_pct(st.chance)} | {_rate(st.drift5)} | {_rate(st.raw_system)} | "
                f"{_rate(st.raw_baseline)} |"
            )
        lines += [
            "",
            "### 事件類型 × 路徑組（不含盤中）",
            "",
            "| 事件 | 組 | 樣本 | 天數 | 系統 | 基準 | 隨機基準 | 逐日系統 | 逐日基準 | 3 日 "
            "| 5 日 | 5 日漂移 | 校正期 | 驗證期 | 信心度 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- "
            "| --- |",
        ]
        for (event_type, group), st in result.groups.items():
            lines.append(
                f"| {event_type} | {group} | {st.system.n} | {st.days} | {_pct(st.system.rate)} | "
                f"{_pct(st.baseline.rate)} | {_pct(st.chance)} | {_pct(st.day_hit)} | "
                f"{_pct(st.day_baseline_hit)} | "
                f"{_rate(st.car3)} | {_rate(st.car5)} | "
                f"{_rate(st.drift5)} | {_rate(st.calibration)} | {_rate(st.validation)} | "
                f"{CONFIDENCE_NAMES[st.confidence]} |"
            )
        short = [
            f"{e} × {g}（{st.system.n} 筆、{st.days} 天）"
            for (e, g), st in result.groups.items()
            if g != TOTAL and (st.system.n < MEDIUM_MIN_N or st.days < MEDIUM_MIN_DAYS)
        ]
        lines += [
            "",
            f"樣本不足 {MEDIUM_MIN_N} 筆或不足 {MEDIUM_MIN_DAYS} 天、留到上線後累積的組："
            + ("、".join(short) or "無"),
            "",
        ]
    return "\n".join(lines)


SAMPLE_FIELDS = (
    "graph", "event_id", "event_type", "as_of", "bucket", "day", "asset_id", "group",
    "direction", "value", "car1", "car3", "car5", "drift3", "drift5", "raw", "baseline",
    "baseline_raw", "overlap", "net", "period",
)  # fmt: skip
GROUP_FIELDS = (
    "graph", "event_type", "group", "n", "hit", "baseline_hit", "hit3", "n3", "hit5", "n5",
    "drift5", "n_drift5", "calibration_hit", "n_calibration", "validation_hit", "n_validation",
    "days", "day_hit", "day_baseline_hit", "confidence", "raw_hit", "raw_baseline_hit", "n_raw",
    "chance", "long_share",
)  # fmt: skip


def report_dir(ingest_mode: str) -> Path:
    return REPORT_DIR / f"{utc_now():%Y%m%d-%H%M%S}_{ingest_mode}"


class SampleWriter:
    """逐筆寫 samples.csv（第一筆樣本進來才建立檔案）。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file = None
        self._writer = None

    def write(self, graph: str, s: Sample) -> None:
        if self._writer is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._file = self.path.open("w", encoding="utf-8", newline="")
            self._writer = csv.writer(self._file)
            self._writer.writerow(SAMPLE_FIELDS)
        self._writer.writerow(
            [
                graph, s.event_id, s.event_type, s.as_of.isoformat(), s.bucket,
                s.day.isoformat(), s.asset_id, s.group, s.direction, s.value,
                s.car[1], s.car[3], s.car[5], s.drift[3], s.drift[5], s.raw,
                s.baseline, s.baseline_raw, int(s.overlap), s.net, s.period,
            ]
        )  # fmt: skip

    def close(self) -> None:
        if self._file is not None:
            self._file.close()

    def __enter__(self) -> "SampleWriter":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def write_report(bt: Backtest, out_dir: Path) -> Path:
    """report.md 與 groups.csv 寫到 out_dir（samples.csv 由 SampleWriter 在回測時寫入）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.md").write_text(render_report(bt), encoding="utf-8", newline="\n")
    with (out_dir / "groups.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(GROUP_FIELDS)
        for r in bt.results:
            for (event_type, group), st in [(("*", TOTAL), r.overall), *r.groups.items()]:
                w.writerow(
                    [
                        r.graph, event_type, group, st.system.n, st.system.rate,
                        st.baseline.rate, st.car3.rate, st.car3.n, st.car5.rate, st.car5.n,
                        st.drift5.rate, st.drift5.n, st.calibration.rate, st.calibration.n,
                        st.validation.rate, st.validation.n, st.days, st.day_hit,
                        st.day_baseline_hit, st.confidence, st.raw_system.rate,
                        st.raw_baseline.rate, st.raw_baseline.n, st.chance, st.long_share,
                    ]
                )  # fmt: skip
    return out_dir
