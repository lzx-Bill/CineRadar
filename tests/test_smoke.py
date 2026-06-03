"""Smoke tests:确保基础包能正常 import,CLI 能正常启动。"""

from __future__ import annotations

from click.testing import CliRunner

from cineradar import __version__
from cineradar.cli import main
from cineradar.notifiers import list_notifiers
from cineradar.sources import list_sources


def test_version_string() -> None:
    assert __version__ == "0.3.0"


def test_imports() -> None:
    # 确保所有基础模块都能 import
    from cineradar import config, db, db_models, exceptions
    from cineradar.notifiers import base as notifier_base
    from cineradar.sources import base as source_base

    assert config is not None
    assert db is not None
    assert db_models is not None
    assert exceptions is not None
    assert source_base is not None
    assert notifier_base is not None


def test_list_sources_returns_list() -> None:
    # 至少返回一个 list(其他 source 任务可能注册了具体实现)
    assert isinstance(list_sources(), list)


def test_list_notifiers_includes_telegram() -> None:
    # telegram 通知渠道在子模块里通过 @register_notifier 注册,
    # 当 notifiers.telegram 被加载后应在列表中。
    from cineradar.notifiers import telegram  # noqa: F401  触发注册

    assert "telegram" in list_notifiers()


def test_cli_version() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["--version"])
    assert result.exit_code == 0
    assert "0.3.0" in result.output


def test_cli_list_sources() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["list-sources"])
    assert result.exit_code == 0
    assert "已注册数据源" in result.output


def test_cli_list_notifiers() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["list-notifiers"])
    assert result.exit_code == 0
    assert "已注册通知渠道" in result.output


def test_cli_help() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    assert "CineRadar" in result.output
