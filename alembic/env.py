"""Alembic migration environment (async).

Loads ``DATABASE_URL`` from CineRadar's runtime config — same logic as
``cineradar.cli.init_db_cmd`` (``.env`` > ``config/local.yaml`` > ``config/default.yaml``).
This keeps the migration target identical to what the application code uses.

Why a custom env.py:
    - Default ``alembic init -t async`` ships with ``target_metadata = None``
      and a hard-coded ``sqlalchemy.url``. We override both so that
      autogenerate sees our actual ORM metadata and migrations run against
      the configured database (not a placeholder driver:// URL).
    - Uses ``render_as_batch=True`` for SQLite so future column-add
      migrations can use ``batch_alter_table`` (required by SQLite for
      ALTER TABLE).

Notes:
    - This file is invoked by ``alembic`` CLI as a plain Python script;
      we do NOT make it a ``cineradar.*`` module.
    - Imported only when ``alembic`` runs migrations; not part of the
      application runtime.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# Import the application's metadata so autogenerate can diff against it.
# Importing ``Base`` triggers model registration on ``Base.metadata``.
from cineradar.config import load_config
from cineradar.db_models import Base

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Override sqlalchemy.url with the runtime config's DATABASE_URL.
# This makes ``alembic upgrade head`` and ``alembic revision --autogenerate``
# operate on the same DB the app uses. The env-var override
# (``DATABASE_URL=sqlite://... uv run alembic upgrade head``) flows through
# ``EnvSettings.database_url`` in ``cineradar.config`` and is respected here.
_db_url = load_config().database.url
if _db_url:
    config.set_main_option("sqlalchemy.url", _db_url)

# Metadata target for autogenerate.
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        # SQLite needs batch mode for ALTER TABLE (column add/drop).
        # Safe to set for other dialects too — it's a no-op there.
        render_as_batch=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
