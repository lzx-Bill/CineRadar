"""TMDB 数据源适配器单元测试(用 respx mock httpx)。

覆盖:
- 字段映射 ``_to_content``
- API 调用(query 参数 / Authorization header)
- 全局限速(快速连发不会超限)
- 重试(5xx 自动重试到 200)
- 重试耗尽(连续超时 → SourceError)
- 缺 API key 启动时 SourceError
- SourceBase 注册 + CLI 集成
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import respx

from cineradar.exceptions import SourceError
from cineradar.sources import get_source, list_sources
from cineradar.sources.tmdb import (
    IMAGE_BASE_URL,
    TMDBClient,
    TMDBMovieSource,
    _to_content,
)


BASE_URL = "https://api.themoviedb.org/3"


# =====================
# 1. 字段映射
# =====================
class TestToContent:
    def test_full_field_mapping(self) -> None:
        sample = {
            "id": 27205,
            "title": "Inception",
            "original_title": "Inception",
            "overview": "A thief who steals corporate secrets...",
            "release_date": "2010-07-15",
            "poster_path": "/oYuLEt3zVCKq57qu2F8dT7NIa6f.jpg",
            "backdrop_path": "/s3TBrRGB1iav7gFOCNx3H31MoES.jpg",
            "vote_average": 8.4,
            "genre_ids": [28, 12, 878],
            "popularity": 100.5,
            "vote_count": 12345,
        }
        c = _to_content(sample)

        assert c.source == "tmdb"
        assert c.external_id == "27205"
        assert c.tmdb_id == 27205
        assert c.type == "movie"
        assert c.title == "Inception"
        assert c.original_title == "Inception"
        assert c.year == 2010
        assert c.release_date == "2010-07-15"
        assert c.overview is not None and "thief" in c.overview
        assert c.poster_url == (
            f"{IMAGE_BASE_URL}/oYuLEt3zVCKq57qu2F8dT7NIa6f.jpg"
        )
        assert c.backdrop_url == (
            f"{IMAGE_BASE_URL}/s3TBrRGB1iav7gFOCNx3H31MoES.jpg"
        )
        assert c.vote_average == 8.4
        assert c.genres == [28, 12, 878]
        # 原始 JSON 完整保留
        assert c.raw_data == sample
        # 没出现的字段(anilist_id / tvdb_id)应保持 None
        assert c.anilist_id is None
        assert c.tvdb_id is None

    def test_year_extraction_from_short_or_missing_date(self) -> None:
        c1 = _to_content({"id": 1, "title": "x"})
        assert c1.year is None
        assert c1.release_date is None

        c2 = _to_content({"id": 2, "title": "x", "release_date": "2020"})
        assert c2.year == 2020

        c3 = _to_content({"id": 3, "title": "x", "release_date": "20a0-01-01"})
        assert c3.year is None  # 非数字年份不抛错,直接 None

    def test_missing_poster_or_backdrop(self) -> None:
        c = _to_content(
            {
                "id": 10,
                "title": "NoPoster",
                "poster_path": None,
                "backdrop_path": None,
            }
        )
        assert c.poster_url is None
        assert c.backdrop_url is None

    def test_poster_path_without_leading_slash(self) -> None:
        c = _to_content(
            {"id": 11, "title": "x", "poster_path": "abc.jpg"}
        )
        assert c.poster_url == f"{IMAGE_BASE_URL}/abc.jpg"

    def test_missing_id_raises(self) -> None:
        with pytest.raises(SourceError, match="缺 id 字段"):
            _to_content({"title": "x"})

    def test_falls_back_to_original_title_when_title_empty(self) -> None:
        c = _to_content({"id": 99, "title": "", "original_title": "原标题"})
        assert c.title == "原标题"


# =====================
# 2. 客户端构造 & 缺 key
# =====================
class TestClientConstruction:
    def test_missing_credentials_raises(self) -> None:
        with pytest.raises(SourceError, match="TMDB 客户端未配置任何凭据"):
            TMDBClient(api_key=None, bearer_token=None)

    def test_api_key_only(self) -> None:
        client = TMDBClient(api_key="k", rate_limit_per_second=0)
        # 没 Authorization header(只用 v3 key)
        assert "Authorization" not in client._client.headers

    def test_bearer_takes_precedence(self) -> None:
        client = TMDBClient(
            api_key="k", bearer_token="t", rate_limit_per_second=0
        )
        assert (
            client._client.headers["Authorization"] == "Bearer t"
        )


# =====================
# 3. API 调用 — query params / header / 限速
# =====================
@pytest.mark.asyncio
class TestApiCalls:
    async def test_v3_api_key_passed_as_query_param(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.get("/movie/popular").respond(
                200, json={"results": []}
            )
            async with TMDBClient(
                api_key="k", rate_limit_per_second=0
            ) as client:
                await client.get_popular()
            assert route.called
            req = route.calls[0].request
            assert req.url.params["api_key"] == "k"
            assert "Authorization" not in req.headers

    async def test_v4_bearer_sets_authorization_header(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.get("/movie/popular").respond(
                200, json={"results": []}
            )
            async with TMDBClient(
                bearer_token="my-v4-token", rate_limit_per_second=0
            ) as client:
                await client.get_popular()
            req = route.calls[0].request
            assert req.headers["Authorization"] == "Bearer my-v4-token"
            # Bearer 模式下不应再带 api_key query
            assert "api_key" not in req.url.params

    async def test_upcoming_uses_region_and_language(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.get("/movie/upcoming").respond(
                200, json={"results": []}
            )
            async with TMDBClient(
                api_key="k", rate_limit_per_second=0
            ) as client:
                await client.get_upcoming(region="JP", language="ja-JP")
            req = route.calls[0].request
            assert req.url.params["region"] == "JP"
            assert req.url.params["language"] == "ja-JP"
            assert req.url.params["api_key"] == "k"

    async def test_trending_uses_correct_path(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.get("/trending/movie/week").respond(
                200, json={"results": []}
            )
            async with TMDBClient(
                api_key="k", rate_limit_per_second=0
            ) as client:
                await client.get_trending()
            assert route.called


# =====================
# 4. Rate limiting
# =====================
@pytest.mark.asyncio
class TestRateLimit:
    async def test_burst_is_throttled(self) -> None:
        # 设限速 = 4 req/s,连发 8 次,理论上至少需要 ~1s 才能跑完
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.get("/movie/popular").respond(200, json={"results": []})

            async with TMDBClient(
                api_key="k", rate_limit_per_second=4
            ) as client:
                start = time.monotonic()
                tasks = [client.get_popular() for _ in range(8)]
                await asyncio.gather(*tasks)
                elapsed = time.monotonic() - start
                # 8 个请求,限速 4/s:至少要 2 个窗口 ~= 1.0s(留余量到 0.9s)
                assert elapsed >= 0.9, f"限速失效: 8 reqs in {elapsed:.2f}s"
                # 同时不应阻塞太久(不应超过 4s —— 那是 16 req 的窗口)
                assert elapsed < 4.0


# =====================
# 5. 重试
# =====================
@pytest.mark.asyncio
class TestRetry:
    async def test_5xx_then_success(self) -> None:
        # 两次 503 后 200 — 验证 tenacity 真的重试了
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.get("/movie/popular").mock(
                side_effect=[
                    httpx.Response(503, text="upstream down"),
                    httpx.Response(503, text="still down"),
                    httpx.Response(200, json={"results": [{"id": 1, "title": "t"}]}),
                ]
            )
            async with TMDBClient(
                api_key="k",
                rate_limit_per_second=0,
                max_retries=3,
            ) as client:
                results = await client.get_popular()
            assert route.call_count == 3
            assert results == [{"id": 1, "title": "t"}]

    async def test_5xx_exhausted_raises_source_error(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.get("/movie/popular").mock(
                side_effect=[httpx.Response(500)] * 5
            )
            async with TMDBClient(
                api_key="k",
                rate_limit_per_second=0,
                max_retries=3,
            ) as client:
                with pytest.raises(SourceError, match="重试 3 次后仍失败"):
                    await client.get_popular()
            assert route.call_count == 3  # 1 + 2 retry

    async def test_4xx_no_retry(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.get("/movie/popular").respond(
                401, text="unauthorized"
            )
            async with TMDBClient(
                api_key="bad", rate_limit_per_second=0, max_retries=3
            ) as client:
                with pytest.raises(SourceError, match="401"):
                    await client.get_popular()
            # 4xx 不应触发重试
            assert route.call_count == 1

    async def test_timeout_exhausted_raises_source_error(self) -> None:
        # 直接从 respx handler 抛 httpx.TimeoutException,
        # 这样 tenacity 会把它当 _TMDBTimeout 重试,不需要让 respx 卡住
        def _timeout(request: httpx.Request) -> None:
            raise httpx.TimeoutException("simulated timeout", request=request)

        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.get("/movie/popular").mock(side_effect=_timeout)
            async with TMDBClient(
                api_key="k",
                rate_limit_per_second=0,
                max_retries=3,
                timeout=10.0,  # httpx 自己别超时 — 我们从 respx 端模拟
            ) as client:
                with pytest.raises(SourceError, match="重试 3 次后仍失败"):
                    await client.get_popular()
            # 初始 1 + 2 retry = 3 次
            assert route.call_count == 3


# =====================
# 6. SourceBase 集成
# =====================
class TestRegistry:
    def test_tmdb_is_registered(self) -> None:
        assert "tmdb" in list_sources()
        assert get_source("tmdb") is TMDBMovieSource


@pytest.mark.asyncio
class TestTMDBMovieSource:
    async def test_from_env_missing_key(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TMDB_API_KEY", "TMDB_BEARER_TOKEN")
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(SourceError, match="TMDB 凭据"):
                TMDBMovieSource.from_env()

    async def test_from_env_with_bearer(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TMDB_API_KEY", "TMDB_BEARER_TOKEN")
        }
        env["TMDB_BEARER_TOKEN"] = "test-bearer"
        with patch.dict(os.environ, env, clear=True):
            src = TMDBMovieSource.from_env(region="CN", language="zh-CN")
            try:
                assert src._client is not None
                assert (
                    src._client._client.headers["Authorization"]
                    == "Bearer test-bearer"
                )
                assert src._options["region"] == "CN"
                assert src._options["language"] == "zh-CN"
            finally:
                await src.aclose()

    async def test_fetch_dedupes_and_converts(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.get("/movie/upcoming").respond(
                200,
                json={
                    "results": [
                        {
                            "id": 1,
                            "title": "Movie A",
                            "release_date": "2025-12-01",
                        }
                    ]
                },
            )
            router.get("/movie/now_playing").respond(
                200,
                json={
                    "results": [
                        {
                            "id": 1,  # 重复 — 跟 upcoming 里同一部
                            "title": "Movie A",
                            "release_date": "2025-12-01",
                        },
                        {
                            "id": 2,
                            "title": "Movie B",
                            "release_date": "2025-06-10",
                        },
                    ]
                },
            )
            router.get("/movie/popular").respond(
                200, json={"results": []}
            )
            router.get("/trending/movie/week").respond(
                200, json={"results": []}
            )

            async with TMDBClient(
                api_key="k", rate_limit_per_second=0
            ) as client:
                src = TMDBMovieSource(config={"options": {}})
                src._client = client
                contents = await src.fetch()

        # 2 部唯一
        assert len(contents) == 2
        ids = {c.external_id for c in contents}
        assert ids == {"1", "2"}
        assert all(c.source == "tmdb" for c in contents)
        assert all(c.type == "movie" for c in contents)

    async def test_fetch_failure_propagates(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.get("/movie/upcoming").respond(
                500, text="upstream down"
            )
            router.get("/movie/now_playing").respond(
                200, json={"results": []}
            )
            router.get("/movie/popular").respond(
                200, json={"results": []}
            )
            router.get("/trending/movie/week").respond(
                200, json={"results": []}
            )

            async with TMDBClient(
                api_key="k",
                rate_limit_per_second=0,
                max_retries=2,
            ) as client:
                src = TMDBMovieSource(config={"options": {}})
                src._client = client
                with pytest.raises(SourceError, match="重试 2 次后仍失败"):
                    await src.fetch()

    async def test_fetch_only_requested_sections(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route_up = router.get("/movie/upcoming").respond(
                200, json={"results": []}
            )
            route_np = router.get("/movie/now_playing").respond(
                200, json={"results": []}
            )
            route_pop = router.get("/movie/popular").respond(
                200,
                json={
                    "results": [
                        {"id": 99, "title": "Popular Only", "release_date": "2025-01-01"}
                    ]
                },
            )
            route_tr = router.get("/trending/movie/week").respond(
                200, json={"results": []}
            )

            async with TMDBClient(
                api_key="k", rate_limit_per_second=0
            ) as client:
                src = TMDBMovieSource(
                    config={"options": {"sections": ["popular"]}}
                )
                src._client = client
                contents = await src.fetch()

        assert len(contents) == 1
        assert contents[0].title == "Popular Only"
        assert route_up.call_count == 0
        assert route_np.call_count == 0
        assert route_pop.call_count == 1
        assert route_tr.call_count == 0


# =====================
# 7. CLI 集成
# =====================
class TestCliIntegration:
    def test_run_once_missing_key_clean_error(self) -> None:
        from click.testing import CliRunner

        from cineradar.cli import main

        runner = CliRunner()
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TMDB_API_KEY", "TMDB_BEARER_TOKEN")
        }
        with patch.dict(os.environ, env, clear=True):
            result = runner.invoke(
                main, ["run-once", "--source", "tmdb"]
            )
        # MVP pipeline 集成后,source.fetch 失败被 pipeline 捕获为
        # RunResult.errors,CLI 统一以 exit 1 表示"本轮有失败/错误"
        # (含 source 失败、notifier 失败、upsert 失败等)
        assert result.exit_code == 1
        # 不应暴露 stack trace —— stderr 包含清晰提示
        combined = (result.output or "") + (result.stderr or "")
        assert "Traceback" not in combined
        assert "TMDB" in combined
        assert "https://www.themoviedb.org/settings/api" in combined
