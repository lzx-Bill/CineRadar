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
import contextlib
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
from cineradar.pipeline import (
    MOCK_SOURCE_MAPPING,
    AniListFixtureSource,
    ContentPipeline,
    FixtureSource,
    TVDBFixtureSource,
)
from cineradar.sources import anilist as _anilist_src  # noqa: F401  触发 register_source
from cineradar.sources import tmdb as _tmdb_src  # noqa: F401  触发 register_source
from cineradar.sources import trakt as _trakt_src  # noqa: F401  触发 register_source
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


def _expand_source_all(enabled_sources: dict[str, Any]) -> list[str]:
    """``--source all`` → 解析为 ``config.sources`` 里所有 ``enabled=True`` 的源。

    返回的列表里可能含 "trakt" — 但 trakt 在 mock 模式下会被 drop。
    """
    names: list[str] = []
    for name, entry in enabled_sources.items():
        if getattr(entry, "enabled", False):
            names.append(name)
    return names


def _build_real_source(name: str, *, region: str | None, language: str, days_back: int) -> Any:
    """根据 source name 构造对应的真实 source 实例。

    Args:
        name: 注册名(``tmdb`` / ``tvdb`` / ``anilist`` / ``trakt`` 等)。
        region: TMDB 区域。
        language: TMDB 语言。
        days_back: TVDB 拉过去 N 天。

    Returns:
        source 实例。

    Raises:
        SourceError: 该 source 名未注册或构造失败。
    """
    if name == "tmdb":
        from cineradar.sources.tmdb import TMDBMovieSource

        return TMDBMovieSource(
            config={"options": {"region": region, "language": language}}
        )
    if name == "tvdb":
        from cineradar.sources.tvdb import TVDBShowSource

        return TVDBShowSource.from_env(days_back=days_back)
    if name == "anilist":
        from cineradar.sources.anilist import AniListAnimeSource

        return AniListAnimeSource.from_env()
    if name == "trakt":
        from cineradar.sources.trakt import TraktSource

        return TraktSource.from_env()
    if name == "rss":
        from cineradar.sources.rss import RSSSource

        return RSSSource()
    # 通用路径:走注册表
    try:
        cls = get_source(name)
    except SourceError as e:
        raise SourceError(f"未知数据源: {name!r}(已注册: {sorted(list_sources())})") from e
    return cls()


def _build_mock_source(name: str) -> Any:
    """根据真实 source name 构造对应的 mock fixture source。

    ``name`` 必须是 :data:`MOCK_SOURCE_MAPPING` 里的 key 之一;
    不在表里 → 抛 :class:`SourceError`(CLI 兜底输出后退出码 2)。
    """
    if name not in MOCK_SOURCE_MAPPING:
        raise SourceError(
            f"数据源 {name!r} 没有对应的 mock fixture。\n"
            f"  已在 MOCK_SOURCE_MAPPING 注册的: {sorted(MOCK_SOURCE_MAPPING)}"
        )
    mock_name = MOCK_SOURCE_MAPPING[name]
    if mock_name == "tmdb_fixture":
        return FixtureSource()
    if mock_name == "tvdb_fixture":
        return TVDBFixtureSource()
    if mock_name == "anilist_fixture":
        return AniListFixtureSource()
    # 兜底:走注册表
    return get_source(mock_name)()


@main.command("run-once")
@click.option(
    "--source",
    "source_names",
    multiple=True,
    required=True,
    help=(
        "数据源名称(可多次指定,或传 'all' 自动用 config 里所有 enabled 源)。"
        " 已注册的:tmdb / tvdb / anilist / trakt / *_fixture(mock 模式)。"
    ),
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
    help=(
        "用 fixture 数据跑(无 API key 也能演示;每个 --source 自动切到对应 *_fixture 源)"
    ),
)
@click.option(
    "--subscriptions",
    "subscriptions_path",
    default=None,
    type=click.Path(exists=False, dir_okay=False, path_type=None),
    help=(
        "订阅规则 YAML/JSON 文件路径(覆盖 config.subscriptions.config_path);"
        " 文件不存在/解析失败时降级为不过滤并打 WARN。"
    ),
)
def run_once_cmd(
    source_names: tuple[str, ...],
    notifiers: tuple[str, ...],
    region: str | None,
    language: str,
    days_back: int,
    mock_data: bool,
    subscriptions_path: str | None,
) -> None:
    """单次拉取并通知(走 ContentPipeline:fetch → dedup → filter → notify)。

    示例::

        # 跑两个 source + 两个 notifier(用真实 API)
        python -m cineradar run-once --source tmdb --source tvdb \\
            --notifier telegram --notifier feishu

        # mock 演示(无需 API key)
        python -m cineradar run-once --source all --notifier console --mock-data

        # 订阅规则覆盖
        python -m cineradar run-once --source tmdb \\
            --subscriptions /path/to/my-subs.yaml
    """
    # 加载配置
    cfg = load_config()
    configure_logging(level=cfg.app.log_level, fmt=cfg.app.log_format)

    # --source all 展开
    if list(source_names) == ["all"]:
        expanded = _expand_source_all(cfg.sources)
        if not expanded:
            click.echo(
                "[ERROR] --source all 但 config.sources 里没有 enabled=True 的源。\n"
                "  提示:在 config/default.yaml 或 config/local.yaml 把对应源 enabled: true。",
                err=True,
            )
            sys.exit(2)
            return
        source_names = tuple(expanded)
        click.echo(f"[INFO] --source all 展开为: {list(source_names)}", err=True)
    elif "all" in source_names:
        click.echo(
            "[ERROR] --source all 必须单独使用(不能和其它 --source 一起)",
            err=True,
        )
        sys.exit(2)
        return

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

        # 2) 构造 sources(mock / real 分支)
        sources: list[Any] = []
        skipped: list[str] = []
        for sname in source_names:
            try:
                if mock_data:
                    if sname in MOCK_SOURCE_MAPPING:
                        src = _build_mock_source(sname)
                    elif sname.endswith("_fixture"):
                        # 直接用 *_fixture 名称:走注册表
                        src = get_source(sname)()
                    else:
                        # 比如 trakt / rss 没有 mock → 跳过
                        click.echo(
                            f"[WARN] --source {sname!r} 在 mock 模式下没有 fixture,"
                            f" 自动跳过。",
                            err=True,
                        )
                        skipped.append(sname)
                        continue
                else:
                    # 真实模式:先校验 source 名是否已注册,再构造
                    if sname not in list_sources():
                        raise SourceError(
                            f"未知数据源: {sname!r}(已注册: {sorted(list_sources())})"
                        )
                    src = _build_real_source(
                        sname,
                        region=region,
                        language=language,
                        days_back=days_back,
                    )
            except SourceError as e:
                click.echo(f"[ERROR] {e}", err=True)
                sys.exit(2)
                return
            sources.append(src)

        if not sources:
            click.echo(
                "[ERROR] 没有可用的 source 跑 pipeline(全部都被 mock 跳过或解析失败)。",
                err=True,
            )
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
        # 优先级:--subscriptions 命令行参数 > cfg.subscriptions.enabled 开关
        # (命令行参数显式开启也强制加载 — 跟"显式 > 隐式"原则一致)
        if subscriptions_path is not None:
            sub_path = Path(subscriptions_path)
            cfg_dir = _find_config_dir()
            if not sub_path.is_absolute():
                # 相对路径:相对 CWD
                sub_path = sub_path  # 已经是相对 CWD,不用再拼 cfg_dir
            try:
                sub_engine = SubscriptionEngine.from_config_file(sub_path)
            except FileNotFoundError:
                click.echo(
                    f"[WARN] --subscriptions 指定的文件不存在: {sub_path},跳过过滤。",
                    err=True,
                )
            except Exception as e:  # noqa: BLE001
                click.echo(
                    f"[WARN] 加载 --subscriptions 文件失败: {e},跳过过滤。",
                    err=True,
                )
        elif cfg.subscriptions.enabled:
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
            sources=sources,
            notifiers=notifier_objs,
            deduplicator=dedup,
            db_session_factory=factory,
            subscription_engine=sub_engine,
        )

        click.echo(
            f"[run-once] sources={pipeline.source_names} notifiers={list(notifiers)} "
            f"region={region!r} language={language!r} days_back={days_back} "
            f"mock={mock_data} subs={'cli' if subscriptions_path else 'cfg'}"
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
            for src in sources:
                close = getattr(src, "aclose", None)
                if close is not None:
                    with contextlib.suppress(Exception):
                        out = close()
                        if asyncio.iscoroutine(out):
                            await out
            for n in notifier_objs:
                with contextlib.suppress(Exception):
                    await n.aclose()
            with contextlib.suppress(Exception):
                await dispose_engine()

        # 6) 输出
        click.echo("")
        click.echo(result.to_table())
        if skipped:
            click.echo(
                f"\n[INFO] mock 模式下跳过了 {len(skipped)} 个无 fixture 的 source: {skipped}",
                err=True,
            )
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
            return bool(await test_send())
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


# 延迟 import,避免循环依赖
from pathlib import Path  # noqa: E402  放在文件末尾避免无谓的顶部 import

if __name__ == "__main__":
    main()
