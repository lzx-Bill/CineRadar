"""CineRadar CLI 入口(基于 click)。

命令:
- ``--version``          显示版本
- ``list-sources``       列出已注册的数据源
- ``list-notifiers``     列出已注册的通知渠道
- ``init-db``            初始化数据库
- ``run-once``           单次拉取(占位,具体逻辑由 Phase 1 后续模块补)
- ``serve``              启动调度器(占位)
- ``test-notify``        发送测试通知(占位)
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import click

from cineradar import __version__
from cineradar.config import load_config
from cineradar.db import create_all, init_engine
from cineradar.notifiers.base import list_notifiers
from cineradar.sources.base import list_sources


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
@click.option("--source", required=True, help="数据源名称")
@click.option("--notifier", "notifiers", multiple=True, help="通知渠道名称(可多次指定)")
@click.option("--mock-data", is_flag=True, help="用 fixture 数据跑(无 API key 也能演示)")
def run_once_cmd(source: str, notifiers: tuple[str, ...], mock_data: bool) -> None:
    """单次拉取并通知。"""
    click.echo(
        f"[run-once] source={source} notifiers={list(notifiers)} mock={mock_data}"
    )
    click.echo("[WARN] 此命令的完整实现由 integration-mvp 任务负责(Phase 1)。")
    sys.exit(2)


@main.command("serve")
def serve_cmd() -> None:
    """启动调度器,长期运行。"""
    click.echo("[serve] 调度器尚未实现,Phase 2 补完。")


@main.command("test-notify")
@click.option("--notifier", required=True, help="通知渠道名称")
def test_notify_cmd(notifier: str) -> None:
    """发送一条测试通知。"""
    click.echo(f"[test-notify] notifier={notifier}")
    click.echo("⚠ 此命令的完整实现由对应 notifier 任务负责。")


if __name__ == "__main__":
    main()
