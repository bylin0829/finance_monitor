"""排程入口。所有排程以 UTC 設定；台北時間的排程（例：08:45 隔夜快照）在註冊時換算。

各擷取工作完成後在 JOBS 註冊。
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger

from finance_monitor.clock import UTC

log = logging.getLogger(__name__)


def _tw_prices_daily() -> None:
    from finance_monitor.ingest.tw_prices import daily_update

    daily_update()


def _market_prices_daily() -> None:
    from finance_monitor.ingest.market_prices import daily_update

    daily_update()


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
