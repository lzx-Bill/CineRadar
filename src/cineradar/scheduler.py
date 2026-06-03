"""CineRadar 调度器(基于 APScheduler AsyncIOScheduler)。

每个 source / notifier 任务以 cron 或 interval 形式注册到全局调度器,
通过 ``add_cron`` / ``add_interval`` / ``start`` / ``shutdown`` 四个方法管理。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from cineradar.config import SchedulerConfig
from cineradar.exceptions import CineRadarError

SchedulerJob = Callable[..., Awaitable[Any]]


class SchedulerError(CineRadarError):
    """调度器相关错误。"""


class CineRadarScheduler:
    """CineRadar 调度器封装(单例)。"""

    _instance: CineRadarScheduler | None = None

    def __init__(self, config: SchedulerConfig | None = None) -> None:
        self._config = config or SchedulerConfig()
        self._scheduler: AsyncIOScheduler = AsyncIOScheduler(
            timezone=self._config.timezone,
            coalesce=self._config.coalesce,
            misfire_grace_time=self._config.misfire_grace_time,
        )

    @classmethod
    def instance(cls) -> CineRadarScheduler:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def add_cron(
        self,
        job: SchedulerJob,
        cron: str,
        job_id: str,
        **kwargs: Any,
    ) -> None:
        """注册一个 cron 任务。``cron`` 是标准 5 段 cron 表达式。"""
        try:
            trigger = CronTrigger.from_crontab(cron, timezone=self._config.timezone)
        except Exception as e:
            raise SchedulerError(f"cron 表达式非法 {cron!r}: {e}") from e
        self._scheduler.add_job(job, trigger=trigger, id=job_id, replace_existing=True, **kwargs)

    def add_interval(
        self,
        job: SchedulerJob,
        seconds: int,
        job_id: str,
        **kwargs: Any,
    ) -> None:
        """注册一个 interval 任务(每 N 秒跑一次)。"""
        trigger = IntervalTrigger(seconds=seconds, timezone=self._config.timezone)
        self._scheduler.add_job(job, trigger=trigger, id=job_id, replace_existing=True, **kwargs)

    def start(self) -> None:
        if not self._scheduler.running:
            self._scheduler.start()

    async def shutdown(self, wait: bool = True) -> None:
        if self._scheduler.running:
            # AsyncIOScheduler.shutdown 在同步路径上调,这里 wrap 一下
            await asyncio.get_running_loop().run_in_executor(None, self._scheduler.shutdown, wait)


__all__ = [
    "SchedulerJob",
    "SchedulerError",
    "SchedulerConfig",
    "CineRadarScheduler",
]
