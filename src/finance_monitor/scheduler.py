"""排程入口。所有排程以 UTC 設定；台北時間的排程（例：08:45 隔夜快照）在註冊時換算。

各擷取工作完成後在 JOBS 註冊，例如：
    JOBS.append(JobSpec("tw_prices_daily", fetch_tw_prices, CronTrigger(hour=8, minute=0)))
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.base import BaseTrigger

from finance_monitor.clock import UTC

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobSpec:
    id: str
    func: Callable[[], None]
    trigger: BaseTrigger


JOBS: list[JobSpec] = []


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
