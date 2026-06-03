"""Alembic migration integration.

This module bridges the runtime database initialization (``Base.metadata.create_all``)
with the new Alembic-managed schema migrations. It exposes:

- :func:`run_upgrade_head` — programmatically run ``alembic upgrade head``.
- :func:`run_stamp_head` — programmatically run ``alembic stamp head`` (mark
  the DB at head without re-running migrations; used for pre-alembic DBs).
- :func:`has_alembic_version_table` — portably check whether the connected
  DB has the ``alembic_version`` table.
- :func:`init_db_smart` — the "smart" entrypoint used by
  :func:`cineradar.cli.init_db_cmd`. Decides between ``alembic upgrade head``
  and ``create_all`` + ``alembic stamp head`` based on the DB's current
  state. This is the low-risk path: pre-alembic databases continue to work
  via the old ``create_all`` fallback, and subsequent invocations of
  ``init-db`` use the new alembic path.

Why a smart fallback (option B from the v0.3 backlog):
    A naive ``init-db`` that always calls ``alembic upgrade head`` would
    break pre-alembic databases that already have ``content`` /
    ``content_notified`` tables from the old ``create_all`` path: the
    init migration's ``CREATE TABLE`` would fail with "table already
    exists". The smart path detects this state and stamps the existing
    schema at head so future ``alembic upgrade head`` runs work.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy.ext.asyncio import AsyncEngine

from cineradar.config import load_config


def _alembic_config_path() -> Path:
    """Locate ``alembic.ini`` from the project root, robust to CWD.

    Walks up from the current working directory looking for an
    ``alembic.ini`` file. Falls back to ``<cwd>/alembic.ini`` if none is
    found (alembic will then error with a clearer message).
    """
    cwd = Path.cwd()
    for ancestor in [cwd, *cwd.parents]:
        candidate = ancestor / "alembic.ini"
        if candidate.is_file():
            return candidate
    return cwd / "alembic.ini"


def _build_alembic_config() -> AlembicConfig:
    """Build an Alembic ``Config`` with the current ``DATABASE_URL``.

    The URL is pulled from :func:`cineradar.config.load_config`, which
    respects the same precedence as runtime (``.env`` > ``local.yaml`` >
    ``default.yaml``). This keeps alembic operations and runtime
    pointing at the same database.
    """
    cfg = AlembicConfig(str(_alembic_config_path()))
    db_url = load_config().database.url
    if db_url:
        cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def run_upgrade_head() -> None:
    """Run ``alembic upgrade head`` synchronously (blocking).

    Idempotent: if the DB is already at head, alembic reports
    "Running upgrade ... -> ..., <message>" with no actual changes.

    Use :func:`run_upgrade_head_async` when calling from inside an
    asyncio event loop (e.g. from the CLI's ``init-db`` command).
    """
    cfg = _build_alembic_config()
    alembic_command.upgrade(cfg, "head")


def run_stamp_head() -> None:
    """Run ``alembic stamp head`` synchronously (blocking).

    Marks the DB at head without applying any migrations. Used to
    migrate pre-alembic databases (where ``content`` /
    ``content_notified`` already exist) into the alembic versioning
    system.

    Use :func:`run_stamp_head_async` when calling from inside an
    asyncio event loop.
    """
    cfg = _build_alembic_config()
    alembic_command.stamp(cfg, "head")


async def run_upgrade_head_async() -> None:
    """Async wrapper around :func:`run_upgrade_head`.

    Runs the sync alembic command in a worker thread to avoid
    ``RuntimeError: asyncio.run() cannot be called from a running
    event loop`` — alembic's ``env.py`` itself uses ``asyncio.run``
    internally, so we need to be off the main event loop.
    """
    await asyncio.to_thread(run_upgrade_head)


async def run_stamp_head_async() -> None:
    """Async wrapper around :func:`run_stamp_head` (see rationale above)."""
    await asyncio.to_thread(run_stamp_head)


async def has_alembic_version_table(engine: AsyncEngine) -> bool:
    """Check if the connected DB has an ``alembic_version`` table.

    Portable across SQLite and PostgreSQL via SQLAlchemy's
    :func:`sqlalchemy.inspect`.
    """
    from sqlalchemy import Connection, inspect

    def _check(sync_conn: Connection) -> bool:
        insp = inspect(sync_conn)
        return "alembic_version" in insp.get_table_names()

    async with engine.connect() as conn:
        return await conn.run_sync(_check)


async def init_db_smart(engine: AsyncEngine) -> str:
    """Smart ``init-db`` entrypoint used by the CLI.

    Logic:

    1. If the ``alembic_version`` table exists, the DB has been migrated
       before → call :func:`run_upgrade_head` (apply any pending
       migrations).
    2. Otherwise (fresh DB or pre-alembic DB), call
       :func:`cineradar.db.create_all` (idempotent — handles both "no
       tables" and "content/content_notified already exist") followed
       by :func:`run_stamp_head` so subsequent ``init-db`` runs take
       the alembic path.

    Returns a short human-readable string describing which path was
    taken (for CLI feedback / log lines).
    """
    # Local import to avoid pulling the engine module at import time
    # (circular import risk: db.py imports nothing from migrations).
    from cineradar.db import create_all as _create_all

    if await has_alembic_version_table(engine):
        await run_upgrade_head_async()
        return "alembic upgrade head"

    # No alembic_version: pre-alembic DB or fresh DB. ``create_all`` is
    # idempotent and handles both cases. Then stamp at head so future
    # ``init-db`` runs use the standard alembic path.
    await _create_all()
    await run_stamp_head_async()
    return "create_all + alembic stamp head"


__all__ = [
    "run_upgrade_head",
    "run_stamp_head",
    "run_upgrade_head_async",
    "run_stamp_head_async",
    "has_alembic_version_table",
    "init_db_smart",
]
