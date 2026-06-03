"""``serve`` 命令相关测试。

覆盖四件事(任务 P1 #8 的硬指标):
1. ``serve`` 子命令被 click 注册 + 支持 --schedule / --source / --notifier / --force
2. ``ServerRunner.start()`` 调 ``scheduler.add_cron`` + ``scheduler.start``;
   ``_shutdown()`` 调 ``scheduler.shutdown(wait=True)``
3. SIGTERM handler 触发后,``_shutdown_event`` 被 set(stop 链路连通)
4. SIGINT handler 触发后,``_shutdown_event`` 被 set

跨平台策略:
- Unix 上 ``add_signal_handler`` 可注册 SIGINT + SIGTERM;
- Windows 上 ``add_signal_handler`` 仅支持 SIGINT,SIGTERM 走 ``signal.signal`` 兜底。
测试通过 monkeypatch 替换 ``loop.add_signal_handler`` / ``signal.signal``
来捕获 handler,跨平台都能验证"信号 → stop()" 链路。

Why these tests:
    ``serve`` 是 v0.3 的新常驻模式。任何以下问题都会让生产环境出故障:
    - signal handler 没装 → systemd 发 SIGTERM 进程不退,被强杀丢数据
    - shutdown 不是 graceful → 正在跑的 pipeline 被砍,content_notified 落库失败
    - cron 没注册 → 进程跑着但什么都不干
    - CLI 选项丢了 → 用户无法 override config 里的节奏
"""

from __future__ import annotations

import asyncio
import signal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from cineradar.cli import main
from cineradar.serve import ServerRunner

# ============================================================
# helpers
# ============================================================


def _make_mock_pipeline() -> MagicMock:
    """构造一个 :class:`MagicMock` 充作 :class:`ContentPipeline`。

    只暴露 :class:`ServerRunner` 实际用到的属性 / 方法:
    - ``source_names`` —— 列表,日志用
    - ``sources`` —— 列表,shutdown 时关 aclose
    - ``_notifiers`` —— 列表,shutdown 时关 aclose
    - ``run()`` —— async 方法,返回 RunResult-like 对象
    """
    pipeline = MagicMock()
    pipeline.source_names = ["mock_src"]
    pipeline.sources = []
    pipeline._notifiers = []
    result = MagicMock()
    result.fetched = 0
    result.new = 0
    result.deduplicated = 0
    result.filtered = 0
    result.notified = 0
    result.failed = 0
    result.errors = []
    pipeline.run = AsyncMock(return_value=result)
    return pipeline


def _make_mock_scheduler() -> MagicMock:
    """构造一个 mock :class:`CineRadarScheduler` 供 ServerRunner 注入。

    - ``add_cron`` / ``start`` 是同步,普通 MagicMock 即可
    - ``shutdown(wait=True)`` 是 async,需要 AsyncMock
    """
    sched = MagicMock()
    sched.add_cron = MagicMock()
    sched.start = MagicMock()
    sched.shutdown = AsyncMock()
    return sched


def _capture_signal_handlers(
    runner: ServerRunner, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """在当前 event loop 里跑 :meth:`ServerRunner._install_signal_handlers`,捕获装上的 handler。

    Returns:
        ``{"loop": {sig: cb}, "signal": {sig: cb}}`` — 装在 ``loop.add_signal_handler``
        的和装在 :func:`signal.signal` 的分别放两个 dict。触发时优先调 loop 路径,
        没有再 fallback 到 signal 路径(模拟 :meth:`_install_signal_handlers` 真实行为)。

    Note:
        真实 ``loop.add_signal_handler(sig, handler, *args)`` 会把 ``*args`` 在 signal
        触发时透传给 handler;我们这里只关心 handler 本身被注册(参数跟
        ``_on_signal(sig)`` 一致 — 即 sig 作为位置参数传入)。fake 接受
        ``*args`` 把 sig 之外的参数丢掉,这样 serve.py 里的
        ``loop.add_signal_handler(sig, self._on_signal, sig)`` 三参能正确进。
    """
    captured: dict[str, Any] = {"loop": {}, "signal": {}}

    def fake_loop_add(sig: int, callback: Any, *args: Any) -> None:
        # 真实接口:loop.add_signal_handler(sig, handler, *args) — 触发时
        # handler(*args) 会被调。serve.py 传的是 (sig,),所以 args=(sig,)。
        captured["loop"][sig] = (callback, args)

    def fake_signal_signal(sig: int, handler: Any) -> None:
        captured["signal"][sig] = handler

    async def _do_install() -> None:
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "add_signal_handler", fake_loop_add)
        monkeypatch.setattr(signal, "signal", fake_signal_signal)
        runner._install_signal_handlers()

    asyncio.run(_do_install())
    return captured


# ============================================================
# 1. CLI 命令注册 + 参数解析
# ============================================================


def test_serve_command_registered() -> None:
    """``serve`` 子命令被 click 注册,且支持 --schedule / --source / --notifier / --force。

    验证:
    - ``--help`` 退出码 0
    - 4 个 option 的帮助文本都在 output 里
    """
    runner = CliRunner()
    result = runner.invoke(main, ["serve", "--help"])
    assert result.exit_code == 0, f"serve --help 失败: {result.output}"
    assert "--schedule" in result.output, f"--schedule 不在 help 里: {result.output}"
    assert "--source" in result.output, f"--source 不在 help 里: {result.output}"
    assert "--notifier" in result.output, f"--notifier 不在 help 里: {result.output}"
    assert "--force" in result.output, f"--force 不在 help 里: {result.output}"


# ============================================================
# 2. ServerRunner 启停
# ============================================================


def test_serve_runner_starts_and_stops() -> None:
    """ServerRunner.start() 调 scheduler.add_cron + scheduler.start;_shutdown 调 shutdown(wait=True)。

    关键不变量:
    - add_cron 用对了 cron 表达式 + job_id
    - shutdown 一定传 ``wait=True``(让正在跑的 pipeline 有机会跑完)
    - aclose 资源关闭不影响主流程(mock pipeline 的 sources / _notifiers 都是空 list)
    """
    pipeline = _make_mock_pipeline()
    mock_sched = _make_mock_scheduler()
    runner = ServerRunner(
        pipeline=pipeline,
        schedule="*/5 * * * *",
        scheduler=mock_sched,
    )

    # start 是同步:注册 cron + 启 scheduler
    runner.start()
    mock_sched.add_cron.assert_called_once()
    mock_sched.start.assert_called_once()

    # 校验 add_cron 收到的参数
    call_args = mock_sched.add_cron.call_args
    # add_cron(job, cron, job_id) — 第二个 positional 是 cron
    # 也可能 kwargs 传:job=..., cron=..., job_id=...
    cron_value = call_args.kwargs.get("cron") or (
        call_args.args[1] if len(call_args.args) >= 2 else None
    )
    job_id_value = call_args.kwargs.get("job_id") or (
        call_args.args[2] if len(call_args.args) >= 3 else None
    )
    assert cron_value == "*/5 * * * *", f"add_cron cron 参数错误: {call_args}"
    assert job_id_value == ServerRunner.DEFAULT_JOB_ID, f"add_cron job_id 错误: {call_args}"

    # _shutdown 是 async:校验 shutdown(wait=True) 被调
    async def _run_shutdown() -> None:
        await runner._shutdown()

    asyncio.run(_run_shutdown())
    mock_sched.shutdown.assert_awaited_once()
    # 一定要 wait=True(让当前 job 跑完),不然强制关停会丢 content_notified 记录
    _, kwargs = mock_sched.shutdown.call_args
    if "wait" in kwargs:
        assert kwargs["wait"] is True, f"shutdown 必须是 wait=True,实际: {kwargs}"
    else:
        # positional wait
        assert mock_sched.shutdown.call_args.args[0] is True, (
            f"shutdown 第一个参数必须是 True,实际: {mock_sched.shutdown.call_args}"
        )


# ============================================================
# 3. SIGTERM → 优雅 shutdown
# ============================================================


def test_serve_sigterm_graceful_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    """SIGTERM handler 触发后,``_shutdown_event`` 被 set(stop 链路连通)。

    跨平台:不直接调 signal.signal()(会真触发 OS 行为),改成 mock
    asyncio loop + signal.signal,捕获注册的 handler,然后手动调 —
    等价于"OS 派发了 SIGTERM"。
    """
    pipeline = _make_mock_pipeline()
    mock_sched = _make_mock_scheduler()
    runner = ServerRunner(pipeline=pipeline, schedule="*/5 * * * *", scheduler=mock_sched)

    captured = _capture_signal_handlers(runner, monkeypatch)

    # 模拟 OS 派发 SIGTERM
    sigterm = signal.SIGTERM
    triggered = False
    if sigterm in captured["loop"]:
        callback, args = captured["loop"][sigterm]
        callback(*args)
        triggered = True
    elif sigterm in captured["signal"]:
        captured["signal"][sigterm](sigterm, None)
        triggered = True

    assert triggered, f"SIGTERM handler 未注册(captured={captured})"
    # stop() 被 handler 调 → _shutdown_event 应被 set
    assert runner._shutdown_event.is_set(), "SIGTERM handler 没触发 stop()"


# ============================================================
# 4. SIGINT → 优雅 shutdown
# ============================================================


def test_serve_sigint_graceful_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    """SIGINT handler(Ctrl+C)触发后,``_shutdown_event`` 被 set。

    跟 SIGINT 测试同形态,只是换成 SIGINT — Unix 上两个都走
    ``add_signal_handler``;Windows 上 SIGINT 也走 loop 路径,SIGTERM 走
    ``signal.signal`` 路径,两条都覆盖。
    """
    pipeline = _make_mock_pipeline()
    mock_sched = _make_mock_scheduler()
    runner = ServerRunner(pipeline=pipeline, schedule="*/5 * * * *", scheduler=mock_sched)

    captured = _capture_signal_handlers(runner, monkeypatch)

    sigint = signal.SIGINT
    triggered = False
    if sigint in captured["loop"]:
        callback, args = captured["loop"][sigint]
        callback(*args)
        triggered = True
    elif sigint in captured["signal"]:
        captured["signal"][sigint](sigint, None)
        triggered = True

    assert triggered, f"SIGINT handler 未注册(captured={captured})"
    assert runner._shutdown_event.is_set(), "SIGINT handler 没触发 stop()"


# ============================================================
# 额外覆盖:stop 幂等性(避免 SIGINT + SIGTERM 同时来时双重 shutdown)
# ============================================================


def test_serve_stop_is_idempotent() -> None:
    """``stop()`` 多次调用安全(幂等) — 防止 SIGINT + SIGTERM 几乎同时来时双重 shutdown。

    不变量:
    - 第二次调 stop() 不会重复 await shutdown(只 _log.debug 一下)
    - _stopped 标志设了之后,后续 stop() 直接 return
    """
    pipeline = _make_mock_pipeline()
    mock_sched = _make_mock_scheduler()
    runner = ServerRunner(pipeline=pipeline, schedule="*/5 * * * *", scheduler=mock_sched)

    runner.start()  # 同步路径

    # 第一次 stop 设 event
    runner.stop()
    assert runner._shutdown_event.is_set()
    assert runner._stopped is True

    # 第二次 stop 应该不重复 set(虽然 set 本身幂等,关键是不抛异常)
    runner.stop()
    runner.stop()
    # _stopped 仍 True
    assert runner._stopped is True


# ============================================================
# 额外覆盖:run_pipeline 异常隔离
# ============================================================


def test_serve_run_pipeline_safe_catches_exceptions() -> None:
    """``_run_pipeline_safe`` 包了 try/except,pipeline.run() 抛错也不冒泡。

    APScheduler 把抛出的异常会记日志但**会让 job 状态变 ERROR**,
    多次失败会触发 misfire;我们希望异常被吞,APScheduler 标 ERROR 即可。
    """
    pipeline = MagicMock()
    pipeline.source_names = ["mock_src"]
    pipeline.sources = []
    pipeline._notifiers = []
    pipeline.run = AsyncMock(side_effect=RuntimeError("boom"))

    mock_sched = _make_mock_scheduler()
    runner = ServerRunner(pipeline=pipeline, schedule="*/5 * * * *", scheduler=mock_sched)

    # _run_pipeline_safe 必须不抛
    async def _check() -> None:
        await runner._run_pipeline_safe()  # 不应 raise

    asyncio.run(_check())
    pipeline.run.assert_awaited_once()
