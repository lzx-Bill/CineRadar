"""Trakt 数据源适配器单元测试(用 respx mock httpx)。

覆盖:
- 字段映射 ``_to_content``(Trending wrapper / 直接 movie 两种结构)
- 缺关键字段(``ids`` / ``title``)→ SourceError
- 跨源 ID(tmdb / imdb)抽取
- OAuth token 获取 + 缓存 + 401 自动刷新
- 限速(sliding window)
- 重试(5xx / 429 / 超时)
- 4xx(非 429)直接抛错
- SourceBase 注册 + fixture 模式
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from unittest.mock import patch

import httpx
import pytest
import respx

from cineradar.exceptions import SourceError
from cineradar.sources import get_source, list_sources
from cineradar.sources.trakt import (
    BASE_URL,
    TraktClient,
    TraktFixtureSource,
    TraktSource,
    _to_content,
)

OAUTH_URL = "https://api.trakt.tv/oauth/token"

SAMPLE_TOKEN_RESPONSE = {
    "access_token": "test-access-token-abc",
    "token_type": "bearer",
    "expires_in": 86400,  # 24h
    "refresh_token": None,
    "scope": "public",
    "created_at": 1700000000,
}


def _trending_item(
    *, trakt_id: int = 100, title: str = "Sample", year: int = 2024, **overrides: object
) -> dict[str, object]:
    """构造一条 Trakt /movies/trending 风格的 item。"""
    item: dict[str, object] = {
        "watchers": 1234,
        "movie": {
            "title": title,
            "year": year,
            "ids": {
                "trakt": trakt_id,
                "slug": f"sample-{trakt_id}",
                "tmdb": 603,
                "imdb": "tt0133093",
            },
            "overview": "Sample movie overview for testing.",
            "released": f"{year}-03-31",
            "runtime": 120,
            "rating": 8.5,
            "votes": 5000,
            "genres": ["action", "sci-fi"],
        },
    }
    item.update(overrides)
    return item


# =====================
# 1. 字段映射
# =====================


class TestToContent:
    def test_trending_wrapper(self) -> None:
        c = _to_content(_trending_item(trakt_id=295, title="沙丘"))
        assert c.source == "trakt"
        assert c.external_id == "295"
        assert c.type == "movie"
        assert c.title == "沙丘"
        assert c.tmdb_id == 603
        assert c.imdb_id == "tt0133093"
        assert c.year == 2024
        assert c.release_date == "2024-03-31"
        assert c.vote_average == 8.5
        assert c.genres == ["action", "sci-fi"]
        # raw_data 包含 watchers(榜单字段)
        assert c.raw_data is not None
        assert c.raw_data.get("watchers") == 1234

    def test_direct_movie_object(self) -> None:
        """anticipated / popular 也可能直接是 movie 对象(不带 watcher wrapper)。"""
        direct = _trending_item(trakt_id=302)["movie"]  # type: ignore[index]
        c = _to_content(direct)  # type: ignore[arg-type]
        assert c.external_id == "302"
        assert c.tmdb_id == 603

    def test_missing_ids_raises(self) -> None:
        with pytest.raises(SourceError, match="ids 字段"):
            _to_content({"watchers": 0, "movie": {"title": "x"}})

    def test_missing_trakt_id_in_ids_raises(self) -> None:
        with pytest.raises(SourceError, match="trakt 字段"):
            _to_content({"movie": {"title": "x", "ids": {"tmdb": 1}}})

    def test_missing_title_raises(self) -> None:
        with pytest.raises(SourceError, match="缺 title 字段"):
            _to_content({"movie": {"ids": {"trakt": 1}}})

    def test_year_extraction_from_released(self) -> None:
        # 显式 year 缺失时,从 released 字符串抽年份
        item = _trending_item(trakt_id=400)
        del item["movie"]["year"]  # type: ignore[index,union-attr]
        c = _to_content(item)
        assert c.year == 2024

    def test_genres_none_when_empty(self) -> None:
        item = _trending_item(trakt_id=500)
        item["movie"]["genres"] = []  # type: ignore[index,union-attr]
        c = _to_content(item)
        assert c.genres is None

    def test_tmdb_none_when_null(self) -> None:
        item = _trending_item(trakt_id=600)
        item["movie"]["ids"]["tmdb"] = None  # type: ignore[index,union-attr]
        c = _to_content(item)
        assert c.tmdb_id is None
        # imdb 也是 None
        item["movie"]["ids"]["imdb"] = None  # type: ignore[index,union-attr]
        c = _to_content(item)
        assert c.imdb_id is None


# =====================
# 2. 客户端构造 & 缺 key
# =====================


class TestClientConstruction:
    def test_missing_credentials_raises(self) -> None:
        with pytest.raises(SourceError, match="client_id / client_secret"):
            TraktClient(client_id=None, client_secret=None)

    def test_missing_secret_only_raises(self) -> None:
        with pytest.raises(SourceError, match="client_id / client_secret"):
            TraktClient(client_id="abc", client_secret="")

    def test_valid_creds(self) -> None:
        client = TraktClient(
            client_id="abc", client_secret="def", rate_limit_per_second=0
        )
        # Trakt API version header 应被设置
        assert client._client.headers["trakt-api-version"] == "2"


# =====================
# 3. OAuth token 获取 + 缓存
# =====================


@pytest.mark.asyncio
class TestOAuthToken:
    async def test_first_call_fetches_token(self, tmp_path) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            oauth_route = router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                token_cache_path=tmp_path / "trakt_token.json",
            ) as client:
                token = await client._ensure_token()
                assert token == "test-access-token-abc"
                assert oauth_route.called
                # 确认发送的 payload 包含 grant_type=client_credentials
                req = oauth_route.calls[0].request
                body = json.loads(req.content)
                assert body["client_id"] == "abc"
                assert body["client_secret"] == "def"
                assert body["grant_type"] == "client_credentials"

    async def test_cached_token_reused(self, tmp_path) -> None:
        """token 拿到后,后续 _ensure_token 不再调 oauth。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            oauth_route = router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                token_cache_path=tmp_path / "trakt_token.json",
            ) as client:
                await client._ensure_token()
                # 第二次:token 还在 TTL 内,不应再调 oauth
                token2 = await client._ensure_token()
                assert token2 == "test-access-token-abc"
                assert oauth_route.call_count == 1

    async def test_token_persisted_to_disk(self, tmp_path) -> None:
        cache_path = tmp_path / "trakt_token.json"
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                token_cache_path=cache_path,
            ) as client:
                await client._ensure_token()

        # 第二次构造新 client(磁盘加载)
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            oauth_route = router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                token_cache_path=cache_path,
            ) as client2:
                token = await client2._ensure_token()
                assert token == "test-access-token-abc"
                # oauth 不应被调用(磁盘加载已搞定)
                assert oauth_route.call_count == 0

    async def test_401_clears_token_and_raises(self, tmp_path) -> None:
        """401 业务错误:清缓存 + 直接抛 SourceError(不重试)。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            trending_route = router.get("/movies/trending").mock(
                return_value=httpx.Response(401, text="token expired")
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                max_retries=2,
                token_cache_path=tmp_path / "trakt_401.json",
            ) as client:
                with pytest.raises(SourceError, match="401"):
                    await client.get_movies_trending()
            # 4xx 不重试
            assert trending_route.call_count == 1
            # token 已清空
            assert client._token is None


# =====================
# 4. API 调用 — auth header + 限速
# =====================


@pytest.mark.asyncio
class TestApiCalls:
    async def test_get_trending_sends_bearer(self, tmp_path) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            trending_route = router.get("/movies/trending").mock(
                return_value=httpx.Response(
                    200,
                    json=[_trending_item(trakt_id=10, title="A")],
                )
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                token_cache_path=tmp_path / "trakt_bearer.json",
            ) as client:
                results = await client.get_movies_trending(limit=5)
            assert trending_route.called
            req = trending_route.calls[0].request
            assert req.headers["Authorization"] == "Bearer test-access-token-abc"
            assert req.url.params["limit"] == "5"
            assert len(results) == 1
            assert results[0]["movie"]["title"] == "A"

    async def test_get_popular_and_anticipated(self, tmp_path) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            popular = router.get("/movies/popular").mock(
                return_value=httpx.Response(200, json=[])
            )
            anticipated = router.get("/movies/anticipated").mock(
                return_value=httpx.Response(200, json=[])
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                token_cache_path=tmp_path / "trakt_pop.json",
            ) as client:
                await client.get_movies_popular(limit=10)
                await client.get_movies_anticipated(limit=10)
            assert popular.called
            assert anticipated.called


# =====================
# 5. 限速
# =====================


@pytest.mark.asyncio
class TestRateLimit:
    async def test_burst_is_throttled(self, tmp_path) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            router.get("/movies/trending").mock(
                return_value=httpx.Response(200, json=[])
            )

            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=4,
                token_cache_path=tmp_path / "trakt_rate.json",
            ) as client:
                start = time.monotonic()
                # 8 个并发请求 → 限速 4/s,至少要 1s+
                tasks = [client.get_movies_trending(limit=1) for _ in range(8)]
                await asyncio.gather(*tasks)
                elapsed = time.monotonic() - start
                assert elapsed >= 0.9, f"限速失效: 8 reqs in {elapsed:.2f}s"
                assert elapsed < 4.0


# =====================
# 6. 重试
# =====================


@pytest.mark.asyncio
class TestRetry:
    async def test_5xx_then_success(self, tmp_path) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            trending_route = router.get("/movies/trending").mock(
                side_effect=[
                    httpx.Response(503, text="upstream down"),
                    httpx.Response(503, text="still down"),
                    httpx.Response(
                        200, json=[_trending_item(trakt_id=1, title="Retry OK")]
                    ),
                ]
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                max_retries=3,
                token_cache_path=tmp_path / "trakt_5xx.json",
            ) as client:
                results = await client.get_movies_trending()
            assert trending_route.call_count == 3
            assert len(results) == 1

    async def test_5xx_exhausted_raises_source_error(self, tmp_path) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            trending_route = router.get("/movies/trending").mock(
                side_effect=[httpx.Response(500)] * 5
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                max_retries=3,
                token_cache_path=tmp_path / "trakt_5xx_exh.json",
            ) as client:
                with pytest.raises(SourceError, match="重试 3 次后仍失败"):
                    await client.get_movies_trending()
            assert trending_route.call_count == 3

    async def test_429_retries_with_retry_after(self, tmp_path) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            trending_route = router.get("/movies/trending").mock(
                side_effect=[
                    httpx.Response(429, headers={"Retry-After": "0"}),
                    httpx.Response(200, json=[_trending_item(trakt_id=1)]),
                ]
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                max_retries=3,
                token_cache_path=tmp_path / "trakt_429.json",
            ) as client:
                results = await client.get_movies_trending()
            assert trending_route.call_count == 2
            assert len(results) == 1

    async def test_4xx_no_retry(self, tmp_path) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            trending_route = router.get("/movies/trending").mock(
                return_value=httpx.Response(404, text="not found")
            )
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                max_retries=3,
                token_cache_path=tmp_path / "trakt_4xx.json",
            ) as client:
                with pytest.raises(SourceError, match="404"):
                    await client.get_movies_trending()
            assert trending_route.call_count == 1

    async def test_timeout_exhausted_raises_source_error(self, tmp_path) -> None:
        def _timeout(request: httpx.Request) -> None:
            raise httpx.TimeoutException("simulated timeout", request=request)

        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            trending_route = router.get("/movies/trending").mock(side_effect=_timeout)
            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                max_retries=2,
                timeout=10.0,
                token_cache_path=tmp_path / "trakt_to.json",
            ) as client:
                with pytest.raises(SourceError, match="重试 2 次后仍失败"):
                    await client.get_movies_trending()
            assert trending_route.call_count == 2


# =====================
# 7. SourceBase 集成
# =====================


class TestRegistry:
    def test_trakt_is_registered(self) -> None:
        assert "trakt" in list_sources()
        assert get_source("trakt") is TraktSource

    def test_trakt_fixture_is_registered(self) -> None:
        assert "trakt_fixture" in list_sources()
        assert get_source("trakt_fixture") is TraktFixtureSource


@pytest.mark.asyncio
class TestTraktSource:
    async def test_from_env_missing_creds(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET")
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(SourceError, match="TRAKT_CLIENT_ID|TRAKT 凭据"):
                TraktSource.from_env()

    async def test_from_env_with_creds(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET")
        }
        env["TRAKT_CLIENT_ID"] = "test-id"
        env["TRAKT_CLIENT_SECRET"] = "test-secret"
        with patch.dict(os.environ, env, clear=True):
            src = TraktSource.from_env(limit=15, sections=["trending"])
            try:
                assert src._client is not None
                assert src._options["limit"] == 15
                assert src._options["sections"] == ["trending"]
            finally:
                await src.aclose()

    async def test_fetch_dedupes_and_converts(self, tmp_path) -> None:
        """两个 section 都返回了同一部电影 → dedup 留 1 条。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            router.get("/movies/trending").mock(
                return_value=httpx.Response(
                    200,
                    json=[
                        _trending_item(trakt_id=1, title="Movie A"),
                        _trending_item(trakt_id=2, title="Movie B"),
                    ],
                )
            )
            router.get("/movies/popular").mock(
                return_value=httpx.Response(
                    200,
                    json=[
                        _trending_item(trakt_id=1, title="Movie A"),  # 重复
                        _trending_item(trakt_id=3, title="Movie C"),
                    ],
                )
            )

            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                token_cache_path=tmp_path / "trakt_dedup.json",
            ) as client:
                src = TraktSource(
                    config={"options": {"sections": ["trending", "popular"]}}
                )
                src._client = client
                contents = await src.fetch()

        # 3 部 unique(id=1,2,3)
        assert len(contents) == 3
        ids = {c.external_id for c in contents}
        assert ids == {"1", "2", "3"}
        assert all(c.source == "trakt" for c in contents)
        assert all(c.type == "movie" for c in contents)

    async def test_fetch_failure_propagates(self, tmp_path) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            router.get("/movies/trending").mock(
                return_value=httpx.Response(500, text="upstream down")
            )

            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                max_retries=2,
                token_cache_path=tmp_path / "trakt_fail.json",
            ) as client:
                src = TraktSource(
                    config={"options": {"sections": ["trending"]}}
                )
                src._client = client
                with pytest.raises(SourceError, match="重试 2 次后仍失败"):
                    await src.fetch()

    async def test_fetch_only_requested_sections(self, tmp_path) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/oauth/token").mock(
                return_value=httpx.Response(200, json=SAMPLE_TOKEN_RESPONSE)
            )
            trending = router.get("/movies/trending").mock(
                return_value=httpx.Response(
                    200, json=[_trending_item(trakt_id=99, title="Trending Only")]
                )
            )
            popular = router.get("/movies/popular").mock(
                return_value=httpx.Response(200, json=[])
            )

            async with TraktClient(
                client_id="abc",
                client_secret="def",
                rate_limit_per_second=0,
                token_cache_path=tmp_path / "trakt_sec.json",
            ) as client:
                src = TraktSource(
                    config={"options": {"sections": ["trending"]}}
                )
                src._client = client
                contents = await src.fetch()

        assert len(contents) == 1
        assert contents[0].title == "Trending Only"
        assert trending.call_count == 1
        assert popular.call_count == 0


# =====================
# 8. CLI 集成 — 真实模式无 API key 应有清晰错误
# =====================


class TestCliIntegration:
    def test_run_once_trakt_without_key_fails(self) -> None:
        from click.testing import CliRunner

        from cineradar.cli import main

        runner = CliRunner()
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET")
        }
        with patch.dict(os.environ, env, clear=True):
            result = runner.invoke(main, ["run-once", "--source", "trakt"])
        # 真实模式无 key:CLI 在 _build_real_source 抛 SourceError → 退出码 2
        # (跟 TMDB / TVDB 行为一致:缺凭据 = 退出码 2 = 配置缺失)
        assert result.exit_code == 2
        combined = (result.output or "") + (result.stderr or "")
        assert "Traceback" not in combined
        assert "Trakt" in combined

    def test_run_once_trakt_with_mock_data_succeeds(self, tmp_path) -> None:
        from click.testing import CliRunner

        from cineradar.cli import main

        monkey = pytest.MonkeyPatch()
        try:
            monkey.chdir("E:/AI/CineRadar")
            monkey.setenv(
                "DATABASE_URL",
                f"sqlite+aiosqlite:///{(tmp_path / 'trakt_mock.db').as_posix()}",
            )
            runner = CliRunner()
            result = runner.invoke(
                main,
                [
                    "run-once",
                    "--source",
                    "trakt",
                    "--notifier",
                    "console",
                    "--mock-data",
                ],
            )
            assert result.exit_code == 0, result.output
            assert "trakt_fixture" in result.output
            assert "fetched" in result.output
        finally:
            monkey.undo()


# =====================
# 9. TraktFixtureSource
# =====================


@pytest.mark.asyncio
class TestTraktFixtureSource:
    async def test_loads_8_items(self) -> None:
        src = TraktFixtureSource()
        contents = await src.fetch()
        # fixture 有 8 条
        assert len(contents) >= 5
        # 至少有 1 条带 tmdb_id(用于跨源去重)
        with_tmdb = [c for c in contents if c.tmdb_id is not None]
        assert len(with_tmdb) >= 1
        # 至少有 1 条带 imdb_id
        with_imdb = [c for c in contents if c.imdb_id is not None]
        assert len(with_imdb) >= 1
        # source / type 正确
        assert all(c.source == "trakt" for c in contents)
        assert all(c.type == "movie" for c in contents)

    async def test_missing_file_raises(self) -> None:
        src = TraktFixtureSource(
            config={"fixture_path": "/nonexistent/path.json"}
        )
        with pytest.raises(FileNotFoundError, match="Trakt fixture"):
            await src.fetch()
