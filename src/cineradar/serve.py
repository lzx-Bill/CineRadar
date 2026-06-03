"""CineRadar ``serve`` 命令 — 长期运行的常驻调度进程。

把"数据源 → 去重 → 订阅过滤 → 通知"四段流水包装成 cron 任务放进
:class:`apscheduler.schedulers.asyncio.AsyncIOScheduler`,配合
:class:`~cineradar.scheduler.CineRadarScheduler` 在一个 Python 进程里
完成 v0.2.0 之前需要"外层 cron + ``run-once``"才能拼起来的事。

为什么需要这个模块
------------------
v0.2.0 之前 ``serve`` 是占位,生产环境靠 ``crontab`` / Task Scheduler
周期触发 ``python -m cineradar run-once ...``。这套方案有几个问题:

1. **进程冷启动开销**:每次 ``run-once`` 都重新 import 整棵树、初始化
   SQLAlchemy 引擎、打开 HTTP 客户端 — 几百毫秒起步,频繁触发时浪费。
2. **多源节奏难对齐**:每个 source 一个 cron 行,但内容相关(都是电影)
   应该一起通知,分开跑会出现"tmdb 8 点先发, tvdb 8:05 再发"的用户体验割裂。
3. **失败重试 / 错过窗口**:外层 cron 自身没有"任务超时 / 错过窗口
   补跑"语义,系统关机错过就丢了。

``serve`` 模式把上面三个问题一次性解决:一个常驻进程里装一份 scheduler,
一个 cron 任务 = 一次完整 pipeline(fetch → dedup → filter → notify),
APScheduler 自带 misfire grace time 和 coalesce 策略。

设计要点
--------
- **解耦**:``ServerRunner`` 只负责"启停 + 优雅 shutdown";具体
  pipeline(拉什么 / 怎么过滤 / 怎么发)由 :class:`ContentPipeline` 负责。
  这样 ``serve`` 模式跟 ``run-once`` 模式走同一份业务代码,不会出现
  "serve 行为 ≠ run-once 行为" 的隐患。
- **跨平台信号**:
  - Unix:用 :meth:`asyncio.AbstractEventLoop.add_signal_handler`(不阻塞
    event loop,handler 在 loop 里跑)。
  - Windows:``add_signal_handler`` 跟 :class:`signal.SIGTERM` 都不被
    asyncio 原生支持 — 退回到 :func:`signal.signal` 注册 handler,
    handler 只设一个 :class:`threading.Event`,主协程轮询事件。
    实际生产中 Windows 多用 Task Scheduler 而不是常驻 ``serve``,
    这层兜底保证在 Windows 上 Ctrl+C 也能优雅退出。
- **优雅 shutdown**:
  :meth:`AsyncIOScheduler.shutdown` 是同步阻塞,在 event loop 里会卡,
  所以包成 :func:`asyncio.to_thread` 跑在线程池里。``wait=True`` 让
  当前正在跑的 job 有机会跑完(``misfire_grace_time`` 内的会被吞掉)。

用法
----
CLI::

    # 默认配置跑
    python -m cineradar serve

    # 临时覆盖节奏
    python -m cineradar serve --schedule "*/15 * * * *"

    # 临时覆盖 source / notifier
    python -m cineradar serve --source tmdb --source tvdb --notifier telegram

程序化::

    from cineradar.serve import ServerRunner

    runner = ServerRunner(pipeline=my_pipeline, schedule="0 */2 * * *")
    runner.run_forever()  # 阻塞,直到 SIGINT / SIGTERM
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import sys
import threading
from collections.abc import Callable
from typing import Any

from cineradar.logger import get_logger
from cineradar.pipeline import ContentPipeline
from cineradar.scheduler import CineRadarScheduler, SchedulerConfig

_log = get_logger("cineradar.serve")


class ServerRunner:
    """常驻 serve 进程:装 scheduler + 监听信号 + 优雅 shutdown。

    Attributes:
        pipeline: 要周期执行的 :class:`ContentPipeline` 实例。
        schedule: 5 段 cron 表达式(``"0 */2 * * *"``)。
        scheduler_config: 传给底层 :class:`CineRadarScheduler` 的配置;
            None 时用 :class:`SchedulerConfig` 默认。
        job_id: APScheduler 任务 ID,默认 ``"cineradar.pipeline"``。
    """

    DEFAULT_JOB_ID: str = "cineradar.pipeline"

    def __init__(
        self,
        pipeline: ContentPipeline,
        schedule: str,
        scheduler_config: SchedulerConfig | None = None,
        job_id: str = DEFAULT_JOB_ID,
        scheduler: CineRadarScheduler | None = None,
    ) -> None:
        self._pipeline = pipeline
        self._schedule = schedule
        self._scheduler_config = scheduler_config or SchedulerConfig()
        self._job_id = job_id
        # 测试可注入 mock scheduler;默认是真实 CineRadarScheduler
        self._scheduler = scheduler or CineRadarScheduler(self._scheduler_config)
        # 跨平台 shutdown 触发器:Windows 用 threading.Event,Unix 用 loop.call_later
        self._shutdown_event = asyncio.Event()
        # 防止 signal handler 重复触发 stop()(SIGINT 一次, SIGTERM 一次,合计 2 次)
        self._stop_lock = threading.Lock()
        self._stopped = False

    # ------------------------------------------------------------------
    # 公开 API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """启动 scheduler,注册 cron 任务。

        注:本方法**不**阻塞 — 调用方需要在 event loop 里
        :func:`asyncio.Event.wait` 或别的"等"操作保持进程存活。
        想"启动 + 阻塞等 shutdown"用 :meth:`run_forever`。
        """
        _log.info(
            "serve.scheduler_starting",
            schedule=self._schedule,
            timezone=str(self._scheduler_config.timezone),
            job_id=self._job_id,
            sources=self._pipeline.source_names,
        )
        # 注册 cron 任务(job 本身是 async function,APScheduler 在 event loop 里跑)
        self._scheduler.add_cron(
            job=self._run_pipeline_safe,
            cron=self._schedule,
            job_id=self._job_id,
        )
        self._scheduler.start()
        _log.info("serve.scheduler_started", job_id=self._job_id)

    async def run_pipeline(self) -> None:
        """跑一次完整 pipeline(``asyncio``-friendly)。

        APScheduler 在 event loop 里直接 ``await`` 这个方法,异常由
        :meth:`_run_pipeline_safe` 接住。手动调用方(单次触发测试等)
        也可以直接用。
        """
        _log.info("serve.pipeline_run_start", sources=self._pipeline.source_names)
        try:
            result = await self._pipeline.run()
        except Exception as e:  # noqa: BLE001
            # run() 内部已经做了异常隔离,这里再兜一层防御
            _log.error("serve.pipeline_run_unhandled_error", error=str(e), exc_info=True)
            return
        _log.info(
            "serve.pipeline_run_done",
            fetched=result.fetched,
            new=result.new,
            deduplicated=result.deduplicated,
            filtered=result.filtered,
            notified=result.notified,
            failed=result.failed,
            errors=len(result.errors),
        )

    async def _run_pipeline_safe(self) -> None:
        """APScheduler 调度的入口 — 包一层 try/except 永不冒泡。"""
        try:
            await self.run_pipeline()
        except Exception as e:  # noqa: BLE001
            # 防御:run() 已隔离,这里再兜一层
            _log.error("serve.pipeline_job_failed", error=str(e), exc_info=True)

    def stop(self) -> None:
        """触发优雅 shutdown。

        幂等:多次调用只生效一次(``_stop_lock`` 保护)。
        设 ``_shutdown_event`` 后,运行中的 :meth:`run_forever` 协程
        会唤醒并调 :meth:`_shutdown` 真正关掉 scheduler。
        """
        with self._stop_lock:
            if self._stopped:
                _log.debug("serve.stop_already_called")
                return
            self._stopped = True
        _log.info("serve.stop_requested")
        # 在当前 event loop 里 schedule;如果在 sync 上下文调
        # (signal handler, Unix only),asyncio 会拒绝 — 所以用
        # call_soon_threadsafe 跨线程都安全
        try:
            loop = asyncio.get_running_loop()
            loop.call_soon_threadsafe(self._shutdown_event.set)
        except RuntimeError:
            # 没在跑的 loop(例如测试里直接调):直接 set
            self._shutdown_event.set()

    async def _shutdown(self) -> None:
        """关掉 scheduler + 清理资源(由 :meth:`run_forever` 调)。"""
        _log.info("serve.shutdown_begin")
        try:
            await self._scheduler.shutdown(wait=True)
        except Exception as e:  # noqa: BLE001
            _log.error("serve.scheduler_shutdown_failed", error=str(e), exc_info=True)
        # 关闭 pipeline 持有的 HTTP 客户端 / SMTP 连接
        await self._close_pipeline_resources()
        _log.info("serve.shutdown_done")

    async def _close_pipeline_resources(self) -> None:
        """关闭 :class:`ContentPipeline` 持有的 aclose 资源。"""
        for src in self._pipeline.sources:
            aclose = getattr(src, "aclose", None)
            if aclose is None:
                continue
            with contextlib.suppress(Exception):
                ret = aclose()
                if asyncio.iscoroutine(ret):
                    await ret
        # notifier 的 aclose 走 ContentPipeline 没有暴露,这里走
        # ``_notifiers`` 私有属性取一下;取不到就跳过(向后兼容)
        notifiers = getattr(self._pipeline, "_notifiers", None) or []
        for n in notifiers:
            aclose = getattr(n, "aclose", None)
            if aclose is None:
                continue
            with contextlib.suppress(Exception):
                ret = aclose()
                if asyncio.iscoroutine(ret):
                    await ret

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    async def run_forever(self) -> None:
        """常驻主循环:start → 等 shutdown event → 优雅关停。

        推荐用法::

            runner = ServerRunner(pipeline=p, schedule="0 */2 * * *")
            await runner.run_forever()  # 在 asyncio.run() 里

        这个方法不会自己装 signal handler — 那是 :func:`install_signal_handlers`
        的职责,让 CLI 层决定"要不要响应 Ctrl+C / kill" 等。
        """
        self.start()
        # 注册 SIGTERM / SIGINT(只在主线程有意义)
        self._install_signal_handlers()
        # 等 shutdown 触发
        await self._shutdown_event.wait()
        await self._shutdown()

    def run_blocking(self) -> None:
        """同步入口:用 :func:`asyncio.run` 跑 :meth:`run_forever`。

        适合 CLI 顶层调用 — 不需要外部再启 event loop。
        """
        asyncio.run(self.run_forever())

    # ------------------------------------------------------------------
    # 信号处理(跨平台)
    # ------------------------------------------------------------------

    def _install_signal_handlers(self) -> None:
        """注册 SIGINT / SIGTERM handler。

        - Unix:优先用 :meth:`asyncio.AbstractEventLoop.add_signal_handler`
          (handler 在 event loop 里跑,无 GIL 竞争)。
        - Windows:``add_signal_handler`` 不支持 ``SIGTERM``;退回到
          :func:`signal.signal` 装普通 handler(handler 只 set event,
          不做 IO,跨线程安全)。

        注:handler 触发后,event loop 在下一个 tick 唤醒
        :meth:`_shutdown_event.wait` 协程,真正关停由 :meth:`_shutdown` 做。
        """
        loop = asyncio.get_running_loop()
        installed = False
        for sig in (signal.SIGINT, signal.SIGTERM):
            # Unix 路径:用 loop.add_signal_handler
            try:
                loop.add_signal_handler(sig, self._on_signal, sig)
                installed = True
                _log.debug("serve.signal_handler_installed", sig=sig, mode="asyncio")
            except (NotImplementedError, RuntimeError, ValueError):
                # Windows:NotImplementedError;某些 Unix 上下文可能 RuntimeError;
                # ValueError 在非主线程调用时抛
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(sig, self._on_signal_sync)
                    installed = True
                    _log.debug("serve.signal_handler_installed", sig=sig, mode="signal")
        if not installed:
            _log.warning("serve.signal_handler_install_failed")

    def _on_signal(self, sig: int) -> None:
        """Unix 路径:在 event loop 里跑的 signal handler。"""
        try:
            name = signal.Signals(sig).name
        except ValueError:
            name = str(sig)
        _log.info("serve.signal_received", signal=name)
        self.stop()

    def _on_signal_sync(self, sig: int, _frame: Any) -> None:
        """Windows 路径:被 :func:`signal.signal` 调的 sync handler。

        只 set event,不做 IO 也不调 asyncio API(因为 sync handler
        跑在主线程,可能打断 event loop 的 socket read)。
        """
        try:
            name = signal.Signals(sig).name
        except (ValueError, AttributeError):
            name = str(sig)
        _log.info("serve.signal_received", signal=name)
        self.stop()


# ============================================================
# 工厂辅助
# ============================================================


JobFactory = Callable[[], ContentPipeline]
"""``ContentPipeline`` 工厂 — 接受 0 参数,返回新实例。

为什么用工厂而不是直接传 pipeline:
    serve 每次 cron 触发都会调一次 ``pipeline.run()``。如果直接传
    ``ContentPipeline`` 实例,所有 cron 触发共享同一份"内部状态"(
    主要是 Deduplicator / session factory);用工厂模式可以让
    ``run_once`` 那条路径(无工厂,单次)跟 ``serve``(每次新实例)
    走完全相同的代码,行为一致。
"""


def build_runner_from_factory(
    factory: JobFactory,
    schedule: str,
    scheduler_config: SchedulerConfig | None = None,
) -> ServerRunner:
    """从工厂 + schedule 构造 :class:`ServerRunner`(每次 cron 触发新建 pipeline)。

    注:为保持跟 ``run-once`` 行为一致,目前工厂模式保留 — ``cli.py``
    暂时还是直接构造一个 :class:`ContentPipeline` 实例传 :class:`ServerRunner`,
    因为单进程下 ``Deduplicator`` / session factory 本来就设计为可重入
    (``Deduplicator.upsert`` 每次新建 session)。需要"每次 cron 完全
    独立 DB 连接"的场景再切工厂模式。
    """
    # 工厂模式预留:目前 CLI 直接传 pipeline 实例,这里只是占位
    raise NotImplementedError(
        "build_runner_from_factory 暂未启用 — CLI 直接传 ContentPipeline 实例。"
    )


__all__ = [
    "ServerRunner",
    "JobFactory",
    "build_runner_from_factory",
]


if __name__ == "__main__":  # pragma: no cover  供调试用,不走测试
    print("serve module — import cineradar.serve and use ServerRunner", file=sys.stderr)
