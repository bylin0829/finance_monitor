"""排程入口。所有排程以 UTC 設定；台北時間的排程（例：08:45 隔夜快照）在註冊時換算。

各擷取工作完成後在 JOBS 註冊。
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from finance_monitor.clock import UTC

log = logging.getLogger(__name__)


def _tw_prices_daily() -> None:
    from finance_monitor.ingest.tw_prices import daily_update

    daily_update()


def _market_prices_daily() -> None:
    from finance_monitor.ingest.market_prices import daily_update

    daily_update()


def _calendar_daily() -> None:
    from finance_monitor.ingest.calendar import daily_update

    daily_update()


def _earnings_daily() -> None:
    from finance_monitor.ingest.earnings import daily_update

    daily_update()


def _index_weights_daily() -> None:
    from finance_monitor.ingest.index_weights import update_index_weights

    update_index_weights()


def _exposures_daily() -> None:
    from finance_monitor import baseline, exposures

    exposures.daily_update()
    baseline.daily_update()


def _overnight_snapshot() -> None:
    from finance_monitor.ingest.overnight import daily_snapshot

    daily_snapshot()


def _scenarios_daily() -> None:
    from finance_monitor.scenarios import daily_update

    daily_update()


def _foreign_flows_daily() -> None:
    """外資籌碼：補最近 10 天的資料，接著寄觀察清單的布局候選警示（沒設定 .env 時不寄）。"""
    from finance_monitor.flow_alerts import poll
    from finance_monitor.ingest.chips import daily_update

    daily_update()
    poll()


def _alerts_poll() -> None:
    from finance_monitor.alerts import poll

    poll()


# 新聞輪詢器記得上次處理到哪裡，整個排程程序共用同一個
_pollers: dict[str, object] = {}


def _gdelt_poll() -> None:
    from finance_monitor.db import get_engine
    from finance_monitor.ingest.gdelt import GdeltPoller

    if "gdelt" not in _pollers:
        _pollers["gdelt"] = GdeltPoller(get_engine())
    poller = _pollers["gdelt"]
    poller.poll()


def _rss_poll() -> None:
    from finance_monitor.config import get_settings
    from finance_monitor.db import get_engine
    from finance_monitor.ingest.rss import RssPoller

    if "rss" not in _pollers:
        _pollers["rss"] = RssPoller(get_engine(), contact_email=get_settings().contact_email)
    poller = _pollers["rss"]
    poller.poll()


def _events_poll() -> None:
    """新聞 → 事件 → 受影響的標的（impacts）。沒有設定 ANTHROPIC_API_KEY 或 EXTRACT_MODEL 時不抽取
    （避免還沒選模型就開始花錢）。"""
    from finance_monitor.config import get_settings

    settings = get_settings()
    if not (settings.anthropic_api_key and settings.extract_model):
        if "events_skipped" not in _pollers:
            log.info("沒有設定 ANTHROPIC_API_KEY 或 EXTRACT_MODEL，排程不做事件抽取")
            _pollers["events_skipped"] = True
        return
    if "events" not in _pollers:
        import anthropic
        from sqlalchemy.orm import Session

        from finance_monitor.candidates import EntityDictionary
        from finance_monitor.db import get_engine
        from finance_monitor.embedding import Embedder
        from finance_monitor.events import EventPipeline
        from finance_monitor.extraction import Extractor

        engine = get_engine()
        with Session(engine) as session:
            entities = EntityDictionary.from_db(session)
        client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
        extractor = Extractor(
            client, settings.extract_model, entities, effort=settings.extract_effort
        )
        _pollers["events"] = EventPipeline(engine, extractor, Embedder())
    from finance_monitor.budget import Budget

    pipeline = _pollers["events"]
    summary = pipeline.run(budget=Budget.from_settings())
    if summary.event_ids:
        from finance_monitor.impacts import update_impacts

        update_impacts(pipeline.engine, summary.event_ids)


@dataclass(frozen=True)
class JobSpec:
    id: str
    func: Callable[[], None]
    trigger: BaseTrigger


JOBS: list[JobSpec] = [
    # 台股 13:30 收盤，證交所與櫃買中心約 14:30 前公布當日行情；台北 16:00 = UTC 08:00。
    # 當天資料若還沒公布，下一次執行會往回補。
    JobSpec(
        "tw_prices_daily",
        _tw_prices_daily,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=0, timezone=UTC),
    ),
    # 美股 16:00（美東）收盤後、台股開盤前：台北 06:30 = UTC 22:30。
    # 每天都跑：SCFI 週五公布，FRED 與央行資料常晚一兩天才更新，整段重抓會自動補上。
    JobSpec(
        "market_prices_daily",
        _market_prices_daily,
        CronTrigger(hour=22, minute=30, timezone=UTC),
    ),
    # 行事曆每天同步一次（spec 寫每週，改成每天才能及早發現改期）；台北 07:00 = UTC 23:00
    JobSpec("calendar_daily", _calendar_daily, CronTrigger(hour=23, minute=0, timezone=UTC)),
    # 大廠財報日每天同步一次，排在行事曆之後：台北 07:10 = UTC 23:10
    JobSpec("earnings_daily", _earnings_daily, CronTrigger(hour=23, minute=10, timezone=UTC)),
    # 期交所的加權指數權重只有最新一天，每天抓一次累積：台北 07:20 = UTC 23:20
    JobSpec(
        "index_weights_daily", _index_weights_daily, CronTrigger(hour=23, minute=20, timezone=UTC)
    ),
    # 因子敏感度與照抄隔夜基準每月一版；每天檢查一次，月底過 10 天（等 FRED 補齊）才估。
    # 排在市場指標（UTC 22:30）之後：台北 07:30 = UTC 23:30
    JobSpec("exposures_daily", _exposures_daily, CronTrigger(hour=23, minute=30, timezone=UTC)),
    # 行事曆劇本：排在行事曆、財報日與係數之後；台北 07:40 = UTC 23:40
    JobSpec("scenarios_daily", _scenarios_daily, CronTrigger(hour=23, minute=40, timezone=UTC)),
    # 隔夜快照：台股開盤前，台北 08:45 = UTC 00:45（同一個日期，所以 mon-fri 不用換算）
    JobSpec(
        "overnight_snapshot",
        _overnight_snapshot,
        CronTrigger(day_of_week="mon-fri", hour=0, minute=45, timezone=UTC),
    ),
    # 外資籌碼：櫃買中心的外資持股 18:00 與 22:00 更新，排在之後；台北 22:30 = UTC 14:30
    JobSpec(
        "foreign_flows_daily",
        _foreign_flows_daily,
        CronTrigger(day_of_week="mon-fri", hour=14, minute=30, timezone=UTC),
    ),
    # 延遲目標：IR／官方 RSS < 10 分鐘、GDELT < 30 分鐘（GDELT 每 15 分鐘出一檔）
    JobSpec("rss_poll", _rss_poll, IntervalTrigger(minutes=5, timezone=UTC)),
    JobSpec("gdelt_poll", _gdelt_poll, IntervalTrigger(minutes=5, timezone=UTC)),
    # 新聞 → 事件 → impacts：每 5 分鐘處理新進的新聞。實體字典在排程啟動時載入，改了字典要重啟排程
    JobSpec("events_poll", _events_poll, IntervalTrigger(minutes=5, timezone=UTC)),
    # 警示：觀察清單的個股出現信心度高、新穎度 ≥ 0.8 的事件時寄 Email（沒設定 .env 時不做事）
    JobSpec("alerts_poll", _alerts_poll, IntervalTrigger(minutes=5, timezone=UTC)),
]


def build_scheduler(jobs: list[JobSpec] | None = None) -> BlockingScheduler:
    scheduler = BlockingScheduler(timezone=UTC)
    for job in JOBS if jobs is None else jobs:
        # coalesce：錯過多次只補跑一次；max_instances=1：同一工作不重疊執行
        scheduler.add_job(
            job.func, job.trigger, id=job.id, coalesce=True, max_instances=1, replace_existing=True
        )
    return scheduler


def run() -> None:
    scheduler = build_scheduler()
    log.info("排程啟動，共 %d 個工作", len(scheduler.get_jobs()))
    scheduler.start()
