"""CineRadar CLI 入口(基于 click)。

命令:
- ``--version``          显示版本
- ``list-sources``       列出已注册的数据源
- ``list-notifiers``     列出已注册的通知渠道
- ``init-db``            初始化数据库
- ``run-once``           单次拉取 → 去重 → 通知(支持 ``--mock-data`` 无 key 演示)
- ``serve``              启动调度器(占位)
- ``test-notify``        发送测试通知(支持已实现 ``test_send`` 的渠道)
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import click

from cineradar import __version__
from cineradar.config import load_config
from cineradar.db import create_all, dispose_engine, get_session_factory, init_engine
from cineradar.dedup import Deduplicator
from cineradar.exceptions import NotifierError, SourceError
from cineradar.logger import configure_logging, get_logger
from cineradar.notifiers import console as _console  # noqa: F401  触发 ConsoleNotifier 注册
from cineradar.notifiers import email as _email  # noqa: F401  触发 EmailNotifier 注册
from cineradar.notifiers import feishu as _feishu  # noqa: F401  触发 FeishuNotifier 注册
from cineradar.notifiers import telegram as _telegram  # noqa: F401  触发 register_notifier
from cineradar.notifiers.base import get_notifier, list_notifiers
from cineradar.pipeline import ContentPipeline, FixtureSource
from cineradar.sources import tmdb as _tmdb_src  # noqa: F401  触发 register_source
from cineradar.sources import anilist as _anilist_src  # noqa: F401  触发 register_source
from cineradar.sources import tvdb as _tvdb_src  # noqa: F401  触发 register_source
from cineradar.sources.base import get_source, list_sources


_log = get_logger("cineradar.cli")


def _echo_table(title: str, rows: list[str]) -> None:
    click.echo(f"\n=== {title} ===")
    if not rows:
        click.echo("(暂无)")
    else:
        for r in rows:
            click.echo(f"  - {r}")
    click.echo("")


@click.group(invoke_without_command=True)
@click.version_option(__version__, prog_name="cineradar")
@click.pass_context
def main(ctx: click.Context) -> None:
    """CineRadar — 全球新片雷达。"""
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@main.command("list-sources")
def list_sources_cmd() -> None:
    """列出已注册的数据源。"""
    _echo_table("已注册数据源", list_sources())


@main.command("list-notifiers")
def list_notifiers_cmd() -> None:
    """列出已注册的通知渠道。"""
    _echo_table("已注册通知渠道", list_notifiers())


@main.command("init-db")
def init_db_cmd() -> None:
    """初始化数据库(创建表)。"""
    cfg = load_config()
    init_engine(cfg.database)

    async def _run() -> None:
        await create_all()
        click.echo("OK: 数据库表已创建")

    asyncio.run(_run())


@main.command("run-once")
@click.option(
    "--source",
    required=True,
    help="数据源名称(已注册的,如 tmdb / tvdb / anilist / tmdb_fixture)",
)
@click.option("--notifier", "notifiers", multiple=True, help="通知渠道名称(可多次指定)")
@click.option(
    "--region",
    default=None,
    help="ISO 3166-1 国家码(影响 TMDB upcoming / now_playing)",
)
@click.option(
    "--language",
    default="zh-CN",
    show_default=True,
    help="TMDB 返回字段语言",
)
@click.option(
    "--days-back",
    default=1,
    show_default=True,
    type=click.IntRange(min=1),
    help="拉过去 N 天内的更新(主要影响 TVDB;默认 1 = 24h)",
)
@click.option(
    "--mock-data",
    is_flag=True,
    help="用 fixture 数据跑(无 API key 也能演示;会自动切到 tmdb_fixture,自动建表)",
)
def run_once_cmd(
    source: str,
    notifiers: tuple[str, ...],
    region: str | None,
    language: str,
    days_back: int,
    mock_data: bool,
) -> None:
    """单次拉取并通知(走 ContentPipeline:fetch → dedup → notify)。"""
    # 加载配置
    cfg = load_config()
    configure_logging(level=cfg.app.log_level, fmt=cfg.app.log_format)

    # mock 模式 → 把 source 切到 tmdb_fixture
    effective_source = "tmdb_fixture" if mock_data else source
    if mock_data and source != "tmdb":
        click.echo(
            f"[INFO] --mock-data 已激活,使用 fixture 数据(忽略 --source {source!r})",
            err=True,
        )

    async def _run() -> None:
        # 1) 数据库引擎
        init_engine(cfg.database)
        # mock 模式默认自动建表(零配置演示体验)
        if mock_data:
            try:
                await create_all()
            except Exception as e:  # noqa: BLE001
                click.echo(f"[ERROR] 自动建表失败: {e}", err=True)
                sys.exit(2)
                return
        factory = get_session_factory()

        # 2) 构造 source
        try:
            src_cls = get_source(effective_source)
        except SourceError as e:
            click.echo(f"[ERROR] {e}", err=True)
            sys.exit(2)
            return

        try:
            if effective_source == "tmdb":
                from cineradar.sources.tmdb import TMDBMovieSource

                src: Any = TMDBMovieSource(
                    config={"options": {"region": region, "language": language}}
                )
            elif effective_source == "tvdb":
                from cineradar.sources.tvdb import TVDBShowSource

                src = TVDBShowSource.from_env(days_back=days_back)
            elif effective_source == "tmdb_fixture":
                # 默认 fixture 路径(cli 不必传)
                src = src_cls()  # FixtureSource() 用默认路径
            else:
                src = src_cls()
        except SourceError as e:
            click.echo(f"[ERROR] 构造 source 失败: {e}", err=True)
            sys.exit(2)
            return

        # 3) 构造 notifier 实例
        notifier_objs: list[Any] = []
        for nname in notifiers:
            try:
                ncls = get_notifier(nname)
            except NotifierError as e:
                click.echo(f"[ERROR] {e}", err=True)
                sys.exit(2)
                return
            try:
                notifier_objs.append(ncls())
            except NotifierError as e:
                click.echo(f"[ERROR] 构造 {nname} 失败: {e}", err=True)
                click.echo(
                    "  提示:在 .env 中设置对应环境变量(参考 .env.example)。",
                    err=True,
                )
                sys.exit(2)
                return

        # 4) 组装 pipeline
        dedup = Deduplicator(factory)
        # 4a) 加载订阅规则(失败时降级为不过滤,不阻塞 run-once)
        from cineradar.config import _find_config_dir  # noqa: PLC0415
        from cineradar.subscriptions import SubscriptionEngine  # noqa: PLC0415

        sub_engine: SubscriptionEngine | None = None
        if cfg.subscriptions.enabled:
            cfg_dir = _find_config_dir()
            sub_path = cfg_dir / cfg.subscriptions.config_path
            try:
                sub_engine = SubscriptionEngine.from_config_file(sub_path)
            except FileNotFoundError:
                click.echo(
                    f"[WARN] 订阅规则文件不存在: {sub_path},跳过过滤。",
                    err=True,
                )
            except Exception as e:  # noqa: BLE001
                click.echo(
                    f"[WARN] 加载订阅规则失败: {e},跳过过滤。",
                    err=True,
                )
        pipeline = ContentPipeline(
            source=src,
            notifiers=notifier_objs,
            deduplicator=dedup,
            db_session_factory=factory,
            subscription_engine=sub_engine,
        )

        click.echo(
            f"[run-once] source={effective_source} notifiers={list(notifiers)} "
            f"region={region!r} language={language!r} days_back={days_back} mock={mock_data}"
        )

        # 5) 运行(异常隔离在 pipeline.run() 内部)
        try:
            result = await pipeline.run()
        except Exception as e:  # noqa: BLE001  兜底
            click.echo(f"[ERROR] pipeline 未捕获的异常: {e}", err=True)
            sys.exit(1)
            return
        finally:
            # 关掉 source 持有的 HTTP 客户端
            close = getattr(src, "aclose", None)
            if close is not None:
                try:
                    out = close()
                    if asyncio.iscoroutine(out):
                        await out
                except Exception:  # noqa: BLE001
                    pass
            for n in notifier_objs:
                try:
                    await n.aclose()
                except Exception:  # noqa: BLE001
                    pass
            try:
                await dispose_engine()
            except Exception:  # noqa: BLE001
                pass

        # 6) 输出
        click.echo("")
        click.echo(result.to_table())
        # 7) 退出码:全部成功 → 0;任一失败 → 1
        if result.errors or result.failed > 0:
            sys.exit(1)
        sys.exit(0)

    asyncio.run(_run())


@main.command("serve")
def serve_cmd() -> None:
    """启动调度器,长期运行。"""
    click.echo("[serve] 调度器尚未实现,Phase 2 补完。")


@main.command("test-notify")
@click.option("--notifier", required=True, help="通知渠道名称")
def test_notify_cmd(notifier: str) -> None:
    """发送一条测试通知。

    退出码:
    - 0: 至少一个 chat 发送成功
    - 1: 通知渠道名未知
    - 2: 配置缺失
    - 3: 运行时异常
    - 4: 全部 chat 发送失败
    """
    # 1) 查注册表
    try:
        cls = get_notifier(notifier)
    except NotifierError as e:
        click.echo(f"[ERROR] {e}", err=True)
        sys.exit(1)

    # 2) 尝试实例化(配置缺失会抛 NotifierError)
    try:
        instance: Any = cls()
    except NotifierError as e:
        click.echo(f"[ERROR] 配置缺失:{e}", err=True)
        click.echo(
            "  提示:请在 .env 中设置对应环境变量(参考 .env.example)。",
            err=True,
        )
        sys.exit(2)

    # 3) 该渠道是否实现了 test_send
    test_send = getattr(instance, "test_send", None)
    if test_send is None:
        click.echo(f"[WARN] notifier {notifier!r} 未实现 test_send,跳过发送。")
        sys.exit(0)

    # 4) 实际发送
    async def _run() -> bool:
        try:
            return await test_send()
        finally:
            aclose = getattr(instance, "aclose", None)
            if aclose is not None:
                await aclose()

    try:
        ok = asyncio.run(_run())
    except Exception as e:  # noqa: BLE001  CLI 边界,统一兜底
        click.echo(f"[ERROR] 发送异常: {e}", err=True)
        sys.exit(3)

    if ok:
        click.echo(f"[OK] 已通过 {notifier} 发送测试消息。")
        sys.exit(0)
    else:
        click.echo(f"[FAIL] {notifier} 发送失败(详见日志)。", err=True)
        sys.exit(4)


if __name__ == "__main__":
    main()
