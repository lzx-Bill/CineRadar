"""真 e2e:Trakt(tmdb 等数据源)真实 API 验证。

跑法
----

无 key 跳:

.. code-block:: bash

    $ uv run pytest -m real tests/e2e/real/test_real_trakt.py
    1 skipped

有 key 真跑:

.. code-block:: bash

    $ export TRAKT_CLIENT_ID=xxx
    $ export TRAKT_CLIENT_SECRET=xxx
    $ uv run pytest -m real tests/e2e/real/test_real_trakt.py -v
    tests/e2e/real/test_real_trakt.py::test_real_trakt_trending PASSED
    tests/e2e/real/test_real_trakt.py::test_real_trakt_popular PASSED

依赖
----
- ``TRAKT_CLIENT_ID`` + ``TRAKT_CLIENT_SECRET`` — https://trakt.tv/oauth/applications/new
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING

import pytest

from cineradar.sources.trakt import TraktClient

if TYPE_CHECKING:
    from tests.e2e.real.conftest import SkipIfNoEnv

pytestmark = pytest.mark.real


def test_real_trakt_trending(skip_if_no_env: SkipIfNoEnv) -> None:
    """调真 Trakt /movies/trending 端点,验返回 list,至少 1 部。"""
    skip_if_no_env("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET")

    async def _run() -> list[dict[str, object]]:
        client = TraktClient(
            client_id=os.environ["TRAKT_CLIENT_ID"],
            client_secret=os.environ["TRAKT_CLIENT_SECRET"],
        )
        try:
            return await client.get_movies_trending(limit=10)
        finally:
            await client.aclose()

    items = asyncio.run(_run())

    # 端点真在跑(不是空数据)
    assert isinstance(items, list)
    assert len(items) >= 1, "Trakt /movies/trending 返回空,检查 API 配额或服务状态"
    # item 必须含 watchers + movie(Trending 端点约定)
    first = items[0]
    assert "movie" in first
    assert "watchers" in first
    assert first["movie"].get("title"), f"首条 item 缺 title: {first!r}"


def test_real_trakt_popular(skip_if_no_env: SkipIfNoEnv) -> None:
    """调真 Trakt /movies/popular 端点,验长期热门 list。"""
    skip_if_no_env("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET")

    async def _run() -> list[dict[str, object]]:
        client = TraktClient(
            client_id=os.environ["TRAKT_CLIENT_ID"],
            client_secret=os.environ["TRAKT_CLIENT_SECRET"],
        )
        try:
            return await client.get_movies_popular(limit=10)
        finally:
            await client.aclose()

    items = asyncio.run(_run())
    assert isinstance(items, list)
    assert len(items) >= 1
    first = items[0]
    assert first.get("title") or first.get("movie", {}).get("title"), (
        f"popular 端点 item 缺 title: {first!r}"
    )
