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
import os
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
    """初始化数据库(创建表 / 应用迁移)。

    走 :func:`cineradar.migrations.init_db_smart` 的"智能"路径:

    - DB 已有 ``alembic_version`` → 跑 ``alembic upgrade head`` 应用待定迁移
    - DB 没有 ``alembic_version``(首次启动 / pre-alembic 旧 DB)
      → ``create_all`` 兜底(幂等)+ ``alembic stamp head`` 标记到 head

    向后兼容:旧 v0.2.0 之前用 ``create_all`` 建的 DB,这个命令照常能
    跑通,只是会把当前 schema stamp 成 head,后续 ``alembic upgrade head``
    也能正常工作。
    """
    cfg = load_config()
    engine = init_engine(cfg.database)

    async def _run() -> None:
        from cineradar.migrations import init_db_smart  # noqa: PLC0415 延迟 import

        path = await init_db_smart(engine)
        click.echo(f"OK: 数据库已初始化 ({path})")

    asyncio.run(_run())


def _expand_source_all(enabled_sources: dict[str, Any]) -> list[str]:
    """``--source all`` → 解析为 ``config.sources`` 里所有 ``enabled=True`` 的源。

    返回的列表里可能含 "trakt" — 但 trakt 在 mock 模式下会被 drop。

    Note:
        这里直接用 ``entry.enabled`` 的 raw 值;``enabled_mode`` 的
        解析在 ``_resolve_enabled_mode`` 里做,显式 ``--source <name>``
        和 ``--source all`` 都会过那道闸门。
    """
    names: list[str] = []
    for name, entry in enabled_sources.items():
        if getattr(entry, "enabled", False):
            names.append(name)
    return names


# ---- enabled_mode 解析 ----
# 一个 source 在 ``enabled_mode="auto"`` 模式下被视为"可跑"需要满足的
# 凭据条件。这里只覆盖**本任务范围**的 Trakt;其它 source
# (TMDB / TVDB / AniList) 走 :func:`_is_source_operational` 的兜底分支,
# 用 ``source.enabled`` 的 raw 值,不破坏现有行为。
#
# 设计取舍:RSS 不在"必需 env 变量"清单里。理由:
#   - RSS 不需要 API key;``feeds`` 字段即使为空,fetch 也会安静返回空
#     (不是错误)。在 ``auto`` 模式下不应挡 RSS。
#   - mock 模式下显式 ``--source rss --mock-data`` 走 fixture,跟
#     ``feeds`` 无关 — 不挡才能保持现有 demo 体验。
_REQUIRED_ENV_FOR_SOURCE: dict[str, tuple[str, ...]] = {
    "trakt": ("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET"),
}


def _is_source_operational(name: str, entry: Any) -> bool:
    """``enabled_mode="auto"`` 时,判断 source 在当前环境下能否真正跑。

    Args:
        name: source 注册名。
        entry: ``SourceEntry``(或兼容 dict)。

    Returns:
        ``True`` 当:
        - 不在已知清单 → 视为"可跑"(未知 source 不挡),保持向后兼容。
        - 在 env 清单里 → 所有必需环境变量都非空。
    """
    return all(os.environ.get(env_name) for env_name in _REQUIRED_ENV_FOR_SOURCE.get(name, ()))


def _resolve_enabled_mode(name: str, entry: Any) -> tuple[bool, str | None]:
    """把 ``entry.enabled`` + ``entry.enabled_mode`` + 凭据状态合成为**有效**的 enabled。

    Returns:
        ``(effective_enabled, skip_reason)``:
        - ``effective_enabled=True`` → 该 source 应该跑。
        - ``effective_enabled=False`` + ``skip_reason`` 非空 → 应该跳过并告警。
        - ``effective_enabled=False`` + ``skip_reason`` 为空 → 用户主动关的,正常跳过。

    三种模式:
        - ``"auto"``:有凭据 / 配置 → effective = True;否则 False + 提示
          "缺 TRAKT_CLIENT_ID 等"。
        - ``"always"``:强制 True(用户自负责无 key 时可能 exit 2)。
        - ``"never"``:强制 False。

    关于 ``enabled=False``(raw 字段):
        - 对 ``--source all`` 路径,我们**先**用 ``enabled=True`` 当门(
          跟旧行为一致),才进入 enabled_mode 解析。
        - 对显式 ``--source <name>`` 路径,``enabled=False`` 被 CLI 显式
          override,**不影响** enabled_mode 解析 — 这样 ``--source rss
          --mock-data`` 等 demo 用法不会被挡。
    """
    mode = getattr(entry, "enabled_mode", "auto")

    if mode == "never":
        return False, None
    if mode == "always":
        # 强制启用;不进行凭据检查(用户显式负责)
        return True, None
    # mode == "auto"
    if _is_source_operational(name, entry):
        return True, None
    # 不在 known 清单的 source 已在 _is_source_operational 返回 True,这里只在已知 source 上命中
    if name in _REQUIRED_ENV_FOR_SOURCE:
        missing = [v for v in _REQUIRED_ENV_FOR_SOURCE[name] if not os.environ.get(v)]
        reason = (
            f"sources.{name} 缺少必需环境变量: {', '.join(missing)}。"
            f"设置后重试,或把 enabled_mode 改成 'never'。"
        )
    else:
        reason = f"sources.{name} 在 auto 模式下不可用(凭据/配置不完整)。"
    return False, reason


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

        return TMDBMovieSource(config={"options": {"region": region, "language": language}})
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
    help=("用 fixture 数据跑(无 API key 也能演示;每个 --source 自动切到对应 *_fixture 源)"),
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

    # --source all 展开 + enabled_mode 解析 + 跳过无 key 的 source(warn)
    skipped_no_key: list[str] = []
    resolved_source_names: list[str] = []
    if list(source_names) == ["all"]:
        for sname in _expand_source_all(cfg.sources):
            entry = cfg.sources.get(sname)
            if entry is None:
                continue
            eff, reason = _resolve_enabled_mode(sname, entry)
            if eff:
                resolved_source_names.append(sname)
            elif reason:
                click.echo(
                    f"[WARN] --source {sname!r} 在 enabled_mode=auto 下不可用:{reason}",
                    err=True,
                )
                skipped_no_key.append(sname)
            # eff=False 且 reason=None:用户主动 enabled=false,静默跳过
        if not resolved_source_names:
            click.echo(
                "[ERROR] --source all 但没有可用的 source(全部都被 enabled_mode 跳过或 enabled=false)。\n"
                "  提示:在 config/local.yaml 把对应源 enabled_mode 改成 'always' 或 'never',"
                "或填好对应凭据 / feeds。",
                err=True,
            )
            sys.exit(2)
            return
        source_names = tuple(resolved_source_names)
        click.echo(f"[INFO] --source all 展开为: {list(source_names)}", err=True)
    elif "all" in source_names:
        click.echo(
            "[ERROR] --source all 必须单独使用(不能和其它 --source 一起)",
            err=True,
        )
        sys.exit(2)
        return
    else:
        # 显式 --source <name>:在 **real 模式** 走 enabled_mode 解析(避免
        # Trakt 无 key 时直接 _build_real_source 抛 SourceError 让用户一脸懵);
        # **mock 模式** 跳过这层 — fixture 数据始终可用,不应该被 key 检测挡掉
        # (保留 ``--source trakt --mock-data`` / ``--source rss --mock-data``
        #  现有 demo 体验)。
        if not mock_data:
            for sname in source_names:
                entry = cfg.sources.get(sname)
                if entry is None:
                    # 不知道该 source 的 config(走注册表 / fixture 模式常见)— 不挡
                    continue
                eff, reason = _resolve_enabled_mode(sname, entry)
                if not eff and reason:
                    click.echo(
                        f"[WARN] --source {sname!r} 在 enabled_mode=auto 下不可用:{reason}",
                        err=True,
                    )
                    skipped_no_key.append(sname)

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
            # 已经在外面判过 enabled_mode=auto 下不可用 → 跳过构造
            # (注意:不要加到 `skipped` — 那会被 "if not sources" 当作"全 mock 失败"
            # 误判成 exit 2)
            if sname in skipped_no_key:
                continue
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
                            f"[WARN] --source {sname!r} 在 mock 模式下没有 fixture, 自动跳过。",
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
            # 全部被跳过:区分两种场景
            # 1. 全是 enabled_mode=auto 因缺凭据 / 配置跳过 → 优雅退出 0
            #    (用户已收 WARN,没有任何"异常"发生)
            # 2. 其它(mock 模式无 fixture / 解析失败)→ 仍按旧行为 exit 2
            if skipped_no_key and not skipped:
                click.echo(
                    f"\n[INFO] 全部 {len(skipped_no_key)} 个 source 因 enabled_mode=auto "
                    f"且缺凭据 / 配置被跳过,无 pipeline 跑:{skipped_no_key}",
                    err=True,
                )
                sys.exit(0)
                return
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
                f"\n[INFO] run-once 跳过了 {len(skipped)} 个 source: {skipped}",
                err=True,
            )
        if skipped_no_key:
            click.echo(
                f"\n[INFO] {len(skipped_no_key)} 个 source 因 enabled_mode=auto 且缺凭据 / 配置被跳过:{skipped_no_key}",
                err=True,
            )
        # 7) 退出码:全部成功 → 0;任一失败 → 1
        if result.errors or result.failed > 0:
            sys.exit(1)
        sys.exit(0)

    asyncio.run(_run())


@main.command("serve")
@click.option(
    "--schedule",
    "schedule",
    default=None,
    help=(
        "5 段 cron 表达式(覆盖 config.scheduler.cron)。"
        " 例:'0 */2 * * *' 每 2 小时,'*/15 * * * *' 每 15 分钟。"
    ),
)
@click.option(
    "--source",
    "source_names",
    multiple=True,
    help=(
        "数据源名称(可多次指定;'all' 等价于 config.sources 里所有 enabled 的源)。"
        " 覆盖 config.scheduler.source。"
    ),
)
@click.option(
    "--notifier",
    "notifiers",
    multiple=True,
    help="通知渠道名称(可多次指定),覆盖 config.scheduler.notifier。",
)
@click.option(
    "--force/--no-force",
    "force",
    default=False,
    help=(
        "即使 config.scheduler.enabled=false 也启动(默认尊重配置,"
        "传 --force 强行启动 — 适合本地调试 / cron 替代实验)。"
    ),
)
def serve_cmd(
    schedule: str | None,
    source_names: tuple[str, ...],
    notifiers: tuple[str, ...],
    force: bool,
) -> None:
    """启动调度器,长期运行(响应 SIGINT / SIGTERM 优雅退出)。

    行为::

      - 读 config.default.yaml(或 local.yaml)里的 ``scheduler`` 段
      - ``scheduler.enabled=false`` 且未传 ``--force`` → 提示并退出 0
      - 构造 :class:`ContentPipeline`(source / notifier 可由 CLI 覆盖)
      - 启动 :class:`ServerRunner`,在 event loop 里跑 cron 任务
      - 收到 SIGINT / SIGTERM → 优雅 shutdown(wait=True 等当前 job 跑完)

    示例::

        # 默认配置(必须 scheduler.enabled=true)
        python -m cineradar serve

        # 临时覆盖节奏(每 15 分钟)
        python -m cineradar serve --schedule '*/15 * * * *'

        # 强制启动(忽略 scheduler.enabled)
        python -m cineradar serve --force

        # 临时只跑 tmdb + feishu
        python -m cineradar serve --source tmdb --notifier feishu
    """
    # 加载配置 + 解析 source/notifier(走 _expand_source_all / _resolve_enabled_mode
    # 跟 run-once 同一份逻辑)
    cfg = load_config()
    configure_logging(level=cfg.app.log_level, fmt=cfg.app.log_format)

    # 1) scheduler.enabled 守门
    if not cfg.scheduler.enabled and not force:
        click.echo(
            "[INFO] config.scheduler.enabled=false(默认)— 不会启动 serve。\n"
            "  提示:把 config/local.yaml 里 scheduler.enabled 改成 true,或加 --force 强行启动。\n"
            "  想用 run-once 走外层 cron,直接用 `python -m cineradar run-once ...`。",
            err=True,
        )
        sys.exit(0)
        return

    # 2) schedule 解析(CLI > config)
    cron_expr = schedule or cfg.scheduler.cron

    # 3) source 解析
    cli_source = list(source_names) if source_names else None
    if cli_source is None:
        # 默认走 cfg.scheduler.source
        if cfg.scheduler.source == "all":
            resolved_source_names = _expand_source_all(cfg.sources)
            # 跟 run-once --source all 一样:enabled_mode=auto 跳过无 key 的
            skipped_no_key: list[str] = []
            final: list[str] = []
            for sname in resolved_source_names:
                entry = cfg.sources.get(sname)
                if entry is None:
                    continue
                eff, reason = _resolve_enabled_mode(sname, entry)
                if eff:
                    final.append(sname)
                elif reason:
                    click.echo(
                        f"[WARN] scheduler.source={sname!r} 在 enabled_mode=auto 下不可用:{reason}",
                        err=True,
                    )
                    skipped_no_key.append(sname)
            if not final:
                click.echo(
                    "[ERROR] scheduler.source=all 但没有可用的 source(凭据 / 配置全缺)。",
                    err=True,
                )
                sys.exit(2)
                return
            source_list = final
        else:
            # 逗号分隔的字符串:"tmdb,tvdb,anilist"
            source_list = [s.strip() for s in cfg.scheduler.source.split(",") if s.strip()]
    elif "all" in cli_source:
        if len(cli_source) != 1:
            click.echo(
                "[ERROR] --source all 必须单独使用(不能和其它 --source 一起)",
                err=True,
            )
            sys.exit(2)
            return
        source_list = _expand_source_all(cfg.sources)
    else:
        source_list = list(cli_source)

    # 4) notifier 解析
    cli_notifier = list(notifiers) if notifiers else None
    if cli_notifier is None:
        notifier_list = [n.strip() for n in cfg.scheduler.notifier.split(",") if n.strip()]
    else:
        notifier_list = list(cli_notifier)

    # 5) 构造 pipeline
    init_engine(cfg.database)
    factory = get_session_factory()
    dedup = Deduplicator(factory)

    # source 实例(mock / real 都不带 — serve 模式默认 real)
    sources: list[Any] = []
    for sname in source_list:
        if sname not in list_sources():
            click.echo(
                f"[ERROR] 未知数据源: {sname!r}(已注册: {sorted(list_sources())})",
                err=True,
            )
            sys.exit(2)
            return
        try:
            sources.append(_build_real_source(sname, region=None, language="zh-CN", days_back=1))
        except SourceError as e:
            click.echo(f"[ERROR] 构造 {sname} 失败: {e}", err=True)
            sys.exit(2)
            return
    if not sources:
        click.echo("[ERROR] serve 命令至少需要一个 source。", err=True)
        sys.exit(2)
        return

    # notifier 实例
    notifier_objs: list[Any] = []
    for nname in notifier_list:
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

    # 订阅引擎(同 run-once 走法)
    sub_engine = None
    if cfg.subscriptions.enabled:
        from cineradar.config import _find_config_dir  # noqa: PLC0415
        from cineradar.subscriptions import SubscriptionEngine  # noqa: PLC0415

        cfg_dir = _find_config_dir()
        sub_path = cfg_dir / cfg.subscriptions.config_path
        try:
            sub_engine = SubscriptionEngine.from_config_file(sub_path)
        except FileNotFoundError:
            click.echo(f"[WARN] 订阅规则文件不存在: {sub_path},跳过过滤。", err=True)
        except Exception as e:  # noqa: BLE001
            click.echo(f"[WARN] 加载订阅规则失败: {e},跳过过滤。", err=True)

    pipeline = ContentPipeline(
        sources=sources,
        notifiers=notifier_objs,
        deduplicator=dedup,
        db_session_factory=factory,
        subscription_engine=sub_engine,
    )

    # 6) 启动 ServerRunner(阻塞 — 直到 SIGINT / SIGTERM)
    from cineradar.serve import ServerRunner  # noqa: PLC0415  延迟 import

    runner = ServerRunner(pipeline=pipeline, schedule=cron_expr, scheduler_config=cfg.scheduler)
    click.echo(
        f"[serve] 启动调度器:schedule={cron_expr!r} "
        f"sources={pipeline.source_names} notifiers={notifier_list} "
        f"tz={cfg.scheduler.timezone}"
    )
    try:
        runner.run_blocking()
    except KeyboardInterrupt:
        # 在 Windows / Unix 没装上 loop signal handler 的极端情况
        # (例如 pytest 在 mock 时),让 KeyboardInterrupt 冒泡 — click
        # 会显示 "Aborted!" 然后 exit 1,但本路径下我们应该走优雅退出
        click.echo("\n[serve] 收到 KeyboardInterrupt,优雅退出…", err=True)
        runner.stop()
        # 再等一次 shutdown
        try:
            asyncio.run(runner._shutdown())  # noqa: SLF001  关闭资源
        except Exception as e:  # noqa: BLE001
            click.echo(f"[WARN] shutdown 异常: {e}", err=True)
    click.echo("[serve] 已退出。")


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

__all__ = [
    "main",
    "_expand_source_all",
    "_is_source_operational",
    "_resolve_enabled_mode",
    "_build_real_source",
    "_build_mock_source",
]


if __name__ == "__main__":
    main()
