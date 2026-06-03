"""Alembic 迁移测试。

覆盖三件事:
1. 空 DB 跑 ``alembic upgrade head`` 后所有表都建好
2. ``alembic upgrade head`` → ``alembic downgrade base`` → ``alembic upgrade head``
   往返无错(可逆)
3. ``cineradar init-db`` CLI 命令仍能工作(向后兼容 — 老的 v0.2.0 路径
   ``create_all`` 仍然是兜底)

每个测试用 ``tmp_path`` 隔离 DB 文件,互不污染。

Why these tests:
    The migration framework is the production schema path. If it breaks
    (broken migration, env.py misconfigured, etc.) we want to catch it
    at CI before the upgrade ships. Round-trip is the only way to
    guarantee the ``downgrade()`` actually works — without it, an
    emergency rollback in production could fail silently.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

from cineradar import db, migrations
from cineradar.cli import main


@pytest.fixture
def tmp_sqlite_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Per-test temp SQLite URL, routed via ``DATABASE_URL`` env var.

    Yields a ``sqlite+aiosqlite:///...`` URL pointing to a file in
    ``tmp_path`` (so the test cleans up automatically). Sets the
    ``DATABASE_URL`` environment variable, which
    :func:`cineradar.config.load_config` (used by both
    :mod:`cineradar.migrations` and ``alembic/env.py``) respects with
    the highest priority.

    We don't monkeypatch ``load_config`` because ``alembic/env.py`` is
    executed as a script by alembic, not imported as a regular module
    (``import alembic.env`` raises ImportError). Env var is the only
    way to reach both code paths.
    """
    db_file = tmp_path / "alembic_test.db"
    url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", url)
    yield url
    # monkeypatch auto-reverts env; tmp_path auto-cleans


def _table_names(db_file: Path) -> set[str]:
    """Read sqlite_master and return all table names (excluding internal)."""
    conn = sqlite3.connect(str(db_file))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    finally:
        conn.close()
    return {row[0] for row in rows}


def test_init_schema_creates_all_tables(tmp_sqlite_url: str, tmp_path: Path) -> None:
    """空 DB → alembic upgrade head 后 content / content_notified / alembic_version 都存在。

    校验 init migration 不是空 migration 且确实建了我们所有业务表。
    """
    db_file = tmp_path / "alembic_test.db"
    assert not db_file.exists(), "tmp_path 应该给我们一个空文件"

    # 跑 upgrade head
    migrations.run_upgrade_head()

    # 校验表
    tables = _table_names(db_file)
    assert "content" in tables
    assert "content_notified" in tables
    assert "alembic_version" in tables

    # 校验 content 表的列(field-by-field 跟 db_models.Content 对得上)
    conn = sqlite3.connect(str(db_file))
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(content)").fetchall()}
    finally:
        conn.close()
    expected_cols = {
        "id", "source", "external_id", "type", "title", "original_title", "year",
        "overview", "poster_url", "backdrop_url", "vote_average", "genres",
        "release_date", "raw_data", "signature", "tmdb_id", "tvdb_id",
        "anilist_id", "imdb_id", "first_seen_at", "updated_at",
    }
    missing = expected_cols - cols
    assert not missing, f"content 表缺字段: {missing}"


def test_upgrade_head_then_downgrade_to_base(tmp_sqlite_url: str, tmp_path: Path) -> None:
    """upgrade head → downgrade base → upgrade head 完整往返必须无错。

    关键是 ``downgrade base`` 后所有业务表都应被删,再 upgrade head
    重建回一致状态。失败意味着 migration 不可逆 — production rollback
    会爆炸。
    """
    db_file = tmp_path / "alembic_test.db"

    # 1) 升级到 head
    migrations.run_upgrade_head()
    assert "content" in _table_names(db_file)
    assert "alembic_version" in _table_names(db_file)

    # 2) 降到 base(空)
    migrations.run_stamp_head.__module__  # sanity: 引用不破坏 linter
    # 真实降级:用 alembic 的 downgrade API(stamp 不能降级,只能标记)
    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig

    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", tmp_sqlite_url)
    alembic_command.downgrade(cfg, "base")

    # 3) 降级后业务表应消失
    assert "content" not in _table_names(db_file), "downgrade base 后 content 应被删"
    assert "content_notified" not in _table_names(db_file)
    # alembic_version 表在 base 状态下存在但为空(alembic 行为)
    conn = sqlite3.connect(str(db_file))
    try:
        rows = conn.execute("SELECT * FROM alembic_version").fetchall()
    finally:
        conn.close()
    assert rows == [], f"alembic_version 在 base 状态应为空,实际: {rows}"

    # 4) 再升级回 head 必须无错
    migrations.run_upgrade_head()
    assert "content" in _table_names(db_file)
    assert "content_notified" in _table_names(db_file)
    assert "alembic_version" in _table_names(db_file)


def test_init_db_command_still_works(tmp_sqlite_url: str, tmp_path: Path) -> None:
    """``cineradar init-db`` 命令仍能用(smart init path)。

    验证向后兼容:老的 v0.2.0 路径 ``create_all`` 仍然是兜底(首次
    启动时检测 alembic_version 不存在 → create_all + stamp head)。

    用 CliRunner 模拟 CLI 调用,monkeypatch 过的 ``load_config`` 把
    DATABASE_URL 指向 tmp_path,跟 production 走相同的代码路径。
    """
    db_file = tmp_path / "alembic_test.db"
    assert not db_file.exists()

    # 关键的副作用:cli.init_db_cmd 会调 init_engine(global 状态)。
    # 之前的测试可能 set 过了 db._engine / db._session_factory。
    # 重置避免污染。
    db._engine = None
    db._session_factory = None

    runner = CliRunner()
    result = runner.invoke(main, ["init-db"])
    assert result.exit_code == 0, f"init-db 失败: {result.output}"
    # 第一次启动:没有 alembic_version → 走 create_all + stamp head 路径
    assert "create_all" in result.output or "stamp" in result.output, (
        f"应该是 create_all + stamp head 路径,实际输出: {result.output!r}"
    )

    # 表都建好了
    tables = _table_names(db_file)
    assert "content" in tables
    assert "content_notified" in tables
    assert "alembic_version" in tables

    # 第二次跑 init-db:alembic_version 已存在 → 走 upgrade head 路径(无 op 也不报错)
    db._engine = None
    db._session_factory = None
    result2 = runner.invoke(main, ["init-db"])
    assert result2.exit_code == 0, f"第二次 init-db 失败: {result2.output}"
    assert "upgrade head" in result2.output, (
        f"第二次应该是 alembic upgrade head 路径,实际输出: {result2.output!r}"
    )

    # 全局状态清理(避免影响其他测试)
    db._engine = None
    db._session_factory = None


def test_init_db_smart_with_preexisting_content_no_alembic(
    tmp_sqlite_url: str, tmp_path: Path
) -> None:
    """Pre-alembic DB 兼容:已有 content/content_notified 但无 alembic_version。

    这是从 v0.2.0 直接升级到 v0.3 的典型场景:DB 已经被 ``create_all``
    建好了,跑 ``init-db`` 应该:create_all 幂等跳过 + alembic stamp head
    把 DB 标记为最新 revision(后续 ``alembic upgrade head`` 正常用)。
    """
    db_file = tmp_path / "alembic_test.db"

    # 模拟 pre-alembic 状态:先 create_all(没有 alembic_version)
    import asyncio

    from cineradar.config import DatabaseConfig
    from cineradar.db import create_all as db_create_all
    from cineradar.db import init_engine

    engine = init_engine(DatabaseConfig(url=tmp_sqlite_url))
    asyncio.run(db_create_all())
    # 此时应该没有 alembic_version
    assert "alembic_version" not in _table_names(db_file)
    assert "content" in _table_names(db_file)

    # 重置 engine 状态(migration helper 会重新 init)
    db._engine = None
    db._session_factory = None

    # 跑 init-db smart
    engine = init_engine(DatabaseConfig(url=tmp_sqlite_url))
    path_used = asyncio.run(migrations.init_db_smart(engine))
    assert "create_all" in path_used and "stamp" in path_used, (
        f"pre-alembic 应该是 create_all + stamp head,实际: {path_used!r}"
    )

    # 现在 alembic_version 应该存在
    assert "alembic_version" in _table_names(db_file)

    # 清理
    db._engine = None
    db._session_factory = None
