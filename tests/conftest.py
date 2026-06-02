"""CineRadar 共享 pytest fixture。"""

from __future__ import annotations

import asyncio
from typing import AsyncIterator

import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from cineradar.db_models import Base


@pytest_asyncio.fixture
async def in_memory_db() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """提供 in-memory SQLite 异步 session 工厂,用于单元测试。"""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        future=True,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield factory
    finally:
        await engine.dispose()
