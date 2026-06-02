"""CineRadar 数据库引擎与会话管理。

基于 SQLAlchemy 2.0 异步 API + aiosqlite(默认)。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from cineradar.config import DatabaseConfig
from cineradar.exceptions import DatabaseError


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _ensure_data_dir(url: str) -> None:
    """SQLite URL 时,自动创建父目录。"""
    if not url.startswith("sqlite"):
        return
    # sqlite+aiosqlite:///./data/cineradar.db
    prefix = "sqlite+aiosqlite:///"
    if not url.startswith(prefix):
        return
    db_path = url[len(prefix):]
    if not db_path or db_path == ":memory:":
        return
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)


def init_engine(db_config: DatabaseConfig) -> AsyncEngine:
    """初始化全局引擎(单例)。"""
    global _engine, _session_factory
    if _engine is not None:
        return _engine

    _ensure_data_dir(db_config.url)

    try:
        _engine = create_async_engine(
            db_config.url,
            echo=db_config.echo,
            pool_size=db_config.pool_size,
            max_overflow=db_config.max_overflow,
            future=True,
        )
        _session_factory = async_sessionmaker(
            _engine, expire_on_commit=False, class_=AsyncSession
        )
    except Exception as e:
        raise DatabaseError(f"创建数据库引擎失败: {e}") from e
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        raise DatabaseError("数据库引擎未初始化,请先调用 init_engine()")
    return _session_factory


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """异步上下文管理器:yield 一个 session,自动 commit/rollback。"""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None


async def create_all() -> None:
    """创建所有表(在 init_db 命令中调用)。"""
    from cineradar.db_models import Base  # 延迟导入避免循环

    eng = _engine
    if eng is None:
        raise DatabaseError("数据库引擎未初始化,请先调用 init_engine()")
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


__all__ = [
    "init_engine",
    "get_session_factory",
    "session_scope",
    "dispose_engine",
    "create_all",
]
