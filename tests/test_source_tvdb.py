# -*- coding: utf-8 -*-
"""TVDB 数据源适配器单元测试(用 respx mock httpx)。

覆盖范围:
- 字段映射 ``_to_content``
- 客户端构造(缺 key 报错)
- JWT 登录 + 缓存 + 过期重登
- Bearer header 自动注入
- 5xx / timeout 自动重试
- 429 Retry-After 解析 + 退避
- 4xx 不重试
- 全局 4 req/s 限速
- ``TVDBShowSource.fetch()`` 端到端:24h 窗口 + 字段映射 + 缺 key
- ``TVDBShowSource.from_env()`` + CLI 集成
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
from cineradar.sources.tvdb import (
    BASE_URL,
    IMAGE_BASE_URL,
    TVDBClient,
    TVDBShowSource,
    _to_content,
)


# =====================
# 1. 字段映射
# =====================
class TestToContent:
    def test_full_field_mapping(self) -> None:
        sample = {
            "id": 81189,
            "name": "Breaking Bad",
            "originalName": "Breaking Bad",
            "overview": "A high school chemistry teacher diagnosed with cancer...",
            "firstAired": "2008-01-20",
            "image": "/banners/posters/81189-1.jpg",
            "banner": "/banners/graphical/81189-g3.jpg",
            "siteRating": 9.2,
            "status": {"id": 1, "name": "Ended"},
            "originalNetwork": {"id": 1, "name": "AMC"},
            "genre": [
                {"id": 18, "name": "Drama"},
                {"id": 80, "name": "Crime"},
            ],
            "averageRuntime": 49,
            "imdbId": "tt0903747",
        }
        c = _to_content(sample)

        assert c.source == "tvdb"
        assert c.external_id == "81189"
        assert c.tvdb_id == 81189
        assert c.type == "tv"
        assert c.title == "Breaking Bad"
        assert c.original_title == "Breaking Bad"
        assert c.year == 2008
        assert c.release_date == "2008-01-20"
        assert c.overview is not None and "chemistry teacher" in c.overview
        assert c.poster_url == f"{IMAGE_BASE_URL}/banners/posters/81189-1.jpg"
        assert c.backdrop_url == f"{IMAGE_BASE_URL}/banners/graphical/81189-g3.jpg"
        assert c.vote_average == 9.2
        assert c.genres == ["Drama", "Crime"]
        assert c.imdb_id == "tt0903747"
        # 原始 JSON 完整保留
        assert c.raw_data == sample
        # 没出现的字段应保持 None
        assert c.tmdb_id is None
        assert c.anilist_id is None

    def test_year_extraction_from_short_or_missing_date(self) -> None:
        c1 = _to_content({"id": 1, "name": "x"})
        assert c1.year is None
        assert c1.release_date is None

        c2 = _to_content({"id": 2, "name": "x", "firstAired": "2020"})
        assert c2.year == 2020

        c3 = _to_content({"id": 3, "name": "x", "firstAired": "20a0-01-01"})
        assert c3.year is None  # 非数字年份 → None,不抛

    def test_genre_with_string_format(self) -> None:
        # TVDB 部分端点可能用 ["Drama", "Crime"] 而不是 [{...}]
        c = _to_content({"id": 1, "name": "x", "genre": ["Drama", "Sci-Fi"]})
        assert c.genres == ["Drama", "Sci-Fi"]

    def test_genre_with_invalid_entries_filtered(self) -> None:
        c = _to_content(
            {
                "id": 1,
                "name": "x",
                "genre": [
                    {"id": 18, "name": "Drama"},
                    {"id": 99, "name": ""},  # 空名 → 跳过
                    None,  # 异常条目 → 跳过
                    "Action",  # 字符串 → 直接保留
                ],
            }
        )
        assert c.genres == ["Drama", "Action"]

    def test_missing_id_raises(self) -> None:
        with pytest.raises(SourceError, match="缺 id 字段"):
            _to_content({"name": "x"})

    def test_missing_name_raises(self) -> None:
        with pytest.raises(SourceError, match="缺 name 字段"):
            _to_content({"id": 1})

    def test_falls_back_to_name_translations(self) -> None:
        # 当 name 为空,从 nameTranslations 取第一个
        c = _to_content(
            {
                "id": 1,
                "name": "",
                "nameTranslations": [
                    {"name": "绝命毒师", "language": "zho"},
                    {"name": "ブレイキング・バッド", "language": "jpn"},
                ],
            }
        )
        assert c.title == "绝命毒师"

    def test_image_with_full_url_unchanged(self) -> None:
        c = _to_content(
            {
                "id": 1,
                "name": "x",
                "image": "https://artworks.thetvdb.com/banners/x.jpg",
            }
        )
        assert c.poster_url == "https://artworks.thetvdb.com/banners/x.jpg"

    def test_image_without_leading_slash_gets_one(self) -> None:
        c = _to_content({"id": 1, "name": "x", "image": "banners/x.jpg"})
        assert c.poster_url == f"{IMAGE_BASE_URL}/banners/x.jpg"


# =====================
# 2. 客户端构造 & 缺 key
# =====================
class TestClientConstruction:
    def test_missing_api_key_raises(self) -> None:
        with pytest.raises(SourceError, match="未配置凭据"):
            TVDBClient(api_key=None, pin="1234")

    def test_missing_pin_raises(self) -> None:
        with pytest.raises(SourceError, match="未配置凭据"):
            TVDBClient(api_key="abc", pin=None)

    def test_empty_string_credentials_raises(self) -> None:
        # 空字符串视同 None(避免后续拼接出空 Bearer)
        with pytest.raises(SourceError, match="未配置凭据"):
            TVDBClient(api_key="", pin="")

    def test_valid_credentials_constructs(self) -> None:
        client = TVDBClient(api_key="abc", pin="1234", rate_limit_per_second=0)
        # 默认 header 里没有 Authorization(JWT 是请求时注入)
        assert "Authorization" not in client._client.headers
        # 内部空 token 状态
        assert client._jwt is None
        assert client._jwt_expires_at == 0.0


# =====================
# 3. JWT 登录 + 缓存 + 过期重登
# =====================
def _login_response(token: str = "jwt-token-abc") -> httpx.Response:
    return httpx.Response(200, json={"status": "success", "data": {"token": token}})


def _series_extended_response(series_id: int = 81189) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "status": "success",
            "data": {
                "id": series_id,
                "name": "Breaking Bad",
                "overview": "Chemistry teacher with cancer",
                "firstAired": "2008-01-20",
                "image": f"/banners/posters/{series_id}.jpg",
                "genre": [{"id": 18, "name": "Drama"}],
                "siteRating": 9.2,
            },
        },
    )


@pytest.mark.asyncio
class TestJwtAuth:
    async def test_jwt_login_then_bearer_header(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            login = router.post("/login").mock(
                side_effect=[
                    _login_response("jwt-A"),
                ]
            )
            series = router.get("/series/81189/extended").respond(
                200,
                json={
                    "status": "success",
                    "data": {
                        "id": 81189,
                        "name": "Breaking Bad",
                        "firstAired": "2008-01-20",
                    },
                },
            )

            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                # 第一次请求 → 触发登录
                data = await client.get_series_extended(81189)

            assert data["id"] == 81189
            assert login.call_count == 1
            assert series.call_count == 1
            # 第二次请求应带 Authorization: Bearer jwt-A
            req = series.calls[0].request
            assert req.headers["Authorization"] == "Bearer jwt-A"

    async def test_jwt_cached_across_requests(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            login = router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "jwt-cached"}}
            )
            # 两次相同 series 拉取
            s1 = router.get("/series/1/extended").respond(
                200,
                json={
                    "status": "success",
                    "data": {"id": 1, "name": "A", "firstAired": "2020-01-01"},
                },
            )
            s2 = router.get("/series/2/extended").respond(
                200,
                json={
                    "status": "success",
                    "data": {"id": 2, "name": "B", "firstAired": "2021-01-01"},
                },
            )

            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                await client.get_series_extended(1)
                await client.get_series_extended(2)

            # 登录只发生 1 次
            assert login.call_count == 1
            assert s1.call_count == 1
            assert s2.call_count == 1
            # 两次请求都带相同 Bearer
            assert s1.calls[0].request.headers["Authorization"] == "Bearer jwt-cached"
            assert s2.calls[0].request.headers["Authorization"] == "Bearer jwt-cached"

    async def test_jwt_relogin_when_expired(self) -> None:
        """手动把 _jwt_expires_at 调成 0,模拟过期,验证会重新登录。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            login = router.post("/login").mock(
                side_effect=[
                    _login_response("jwt-first"),
                    _login_response("jwt-second"),
                ]
            )
            router.get("/series/1/extended").respond(
                200,
                json={"status": "success", "data": {"id": 1, "name": "A"}},
            )
            router.get("/series/2/extended").respond(
                200,
                json={"status": "success", "data": {"id": 2, "name": "B"}},
            )

            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                # 第一次请求 → 登录拿 jwt-first
                await client.get_series_extended(1)
                # 模拟过期
                client._jwt_expires_at = 0.0
                # 第二次请求 → 重新登录拿 jwt-second
                await client.get_series_extended(2)

            assert login.call_count == 2  # 重登了

    async def test_login_failure_raises_source_error(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(401, text="invalid pin")
            async with TVDBClient(
                api_key="bad", pin="bad", rate_limit_per_second=0
            ) as client:
                with pytest.raises(SourceError, match="登录失败 401"):
                    await client.get_series_extended(1)

    async def test_login_non_json_raises(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(200, text="not json")
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                with pytest.raises(SourceError, match="非 JSON"):
                    await client.get_series_extended(1)

    async def test_login_response_without_token_raises(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {}}
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                with pytest.raises(SourceError, match="响应无 token"):
                    await client.get_series_extended(1)


# =====================
# 4. 业务端点 — 系列更新 / 详情 / 季 / 单集 / 搜索
# =====================
@pytest.mark.asyncio
class TestEndpoints:
    async def test_get_series_updates_parses_ids(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            login = router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/updateseries").respond(
                200,
                json={
                    "status": "success",
                    "data": [
                        {"id": 81189, "lastUpdated": 1700000000},
                        {"id": 12345, "lastUpdated": 1700000100},
                        {"id": 81189},  # 重复 id
                    ],
                },
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                ids = await client.get_series_updates(since=1700000000)
            # 去重
            assert ids == [12345, 81189]
            assert login.call_count == 1
            assert route.call_count == 1
            # 验证 query 参数
            req = route.calls[0].request
            assert req.url.params["since"] == "1700000000"
            assert req.url.params["type"] == "episodes"

    async def test_get_series_updates_with_datetime(self) -> None:
        from datetime import datetime, timezone

        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/updateseries").respond(
                200, json={"status": "success", "data": [{"id": 1}]}
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                # 传 datetime
                await client.get_series_updates(
                    since=datetime(2024, 1, 1, tzinfo=timezone.utc)
                )
            req = route.calls[0].request
            assert req.url.params["since"] == "1704067200"  # 2024-01-01 UTC

    async def test_get_series_updates_none_uses_24h(self) -> None:
        """``since=None`` 时自动取 24h 前(默认行为)。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/updateseries").respond(
                200, json={"status": "success", "data": []}
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                before = int(time.time()) - 24 * 3600
                await client.get_series_updates()
            req = route.calls[0].request
            sent_since = int(req.url.params["since"])
            # 允许 ±5s 漂移
            assert abs(sent_since - before) < 5

    async def test_get_series_extended_returns_data(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/series/81189/extended").respond(
                200,
                json={
                    "status": "success",
                    "data": {"id": 81189, "name": "Breaking Bad"},
                },
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                data = await client.get_series_extended(81189)
            assert data["id"] == 81189
            assert route.call_count == 1

    async def test_get_season_extended(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get(
                "/series/81189/seasons/default"
            ).respond(
                200,
                json={
                    "status": "success",
                    "data": [
                        {"id": 123, "number": 1, "type": {"id": 1, "name": "default"}},
                        {"id": 124, "number": 2, "type": {"id": 1, "name": "default"}},
                    ],
                },
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                seasons = await client.get_season_extended(81189, "default")
            assert len(seasons) == 2
            assert seasons[0]["number"] == 1
            assert route.call_count == 1

    async def test_get_episode_extended(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/episodes/100/extended").respond(
                200,
                json={
                    "status": "success",
                    "data": {
                        "id": 100,
                        "name": "Pilot",
                        "aired": "2008-01-20",
                        "runtime": 58,
                    },
                },
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                ep = await client.get_episode_extended(100)
            assert ep["name"] == "Pilot"
            assert route.call_count == 1

    async def test_search_series(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/search").respond(
                200,
                json={
                    "status": "success",
                    "data": [
                        {"id": 81189, "name": "Breaking Bad"},
                        {"id": 12345, "name": "Breaking Bad (2017)"},
                    ],
                },
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                results = await client.search_series("Breaking Bad", limit=5)
            assert len(results) == 2
            assert route.call_count == 1
            req = route.calls[0].request
            assert req.url.params["query"] == "Breaking Bad"
            assert req.url.params["type"] == "series"
            assert req.url.params["limit"] == "5"

    async def test_search_series_empty_query_returns_empty(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                results = await client.search_series("   ")
            assert results == []


# =====================
# 5. 重试 — 5xx / timeout / 429 / 4xx
# =====================
@pytest.mark.asyncio
class TestRetry:
    async def test_5xx_then_success(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/series/1/extended").mock(
                side_effect=[
                    httpx.Response(503, text="upstream"),
                    httpx.Response(503, text="still"),
                    httpx.Response(
                        200,
                        json={
                            "status": "success",
                            "data": {"id": 1, "name": "A"},
                        },
                    ),
                ]
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0, max_retries=3
            ) as client:
                data = await client.get_series_extended(1)
            assert data["id"] == 1
            assert route.call_count == 3

    async def test_5xx_exhausted_raises_source_error(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/series/1/extended").mock(
                side_effect=[httpx.Response(500)] * 5
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0, max_retries=3
            ) as client:
                with pytest.raises(SourceError, match="重试 3 次后仍失败"):
                    await client.get_series_extended(1)
            # 1 + 2 retry = 3
            assert route.call_count == 3

    async def test_4xx_no_retry(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/series/9999999/extended").respond(
                404, text="not found"
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0, max_retries=3
            ) as client:
                with pytest.raises(SourceError, match="404"):
                    await client.get_series_extended(9999999)
            # 4xx 不重试
            assert route.call_count == 1

    async def test_429_with_retry_after(self) -> None:
        """429 + Retry-After → 自动 sleep 后重试,最终成功。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/series/1/extended").mock(
                side_effect=[
                    httpx.Response(429, headers={"Retry-After": "1"}, text="slow down"),
                    httpx.Response(
                        200,
                        json={
                            "status": "success",
                            "data": {"id": 1, "name": "A"},
                        },
                    ),
                ]
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0, max_retries=3
            ) as client:
                start = time.monotonic()
                data = await client.get_series_extended(1)
                elapsed = time.monotonic() - start
            assert data["id"] == 1
            assert route.call_count == 2
            # 至少 sleep 了 Retry-After=1s
            assert elapsed >= 0.9, f"expected ~1s sleep, got {elapsed:.2f}s"

    async def test_429_exhausted(self) -> None:
        """连续 429 → 重试耗尽,抛 SourceError 并说明 Retry-After。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/series/1/extended").respond(
                429, headers={"Retry-After": "5"}, text="slow down"
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0, max_retries=2
            ) as client:
                with pytest.raises(SourceError, match="限流 2 次后仍失败"):
                    await client.get_series_extended(1)
            assert route.call_count == 2

    async def test_timeout_exhausted_raises_source_error(self) -> None:
        def _timeout(request: httpx.Request) -> None:
            raise httpx.TimeoutException("simulated", request=request)

        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/series/1/extended").mock(side_effect=_timeout)
            async with TVDBClient(
                api_key="k",
                pin="p",
                rate_limit_per_second=0,
                max_retries=3,
                timeout=10.0,
            ) as client:
                with pytest.raises(SourceError, match="重试 3 次后仍失败"):
                    await client.get_series_extended(1)
            assert route.call_count == 3

    async def test_401_business_error_clears_jwt(self) -> None:
        """业务 401(非 429) → 立即抛 SourceError,不重试。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            route = router.get("/series/1/extended").respond(401, text="unauthorized")
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0, max_retries=3
            ) as client:
                with pytest.raises(SourceError, match="401"):
                    await client.get_series_extended(1)
            # 不重试
            assert route.call_count == 1
            # 401 触发了清缓存
            assert client._jwt is None


# =====================
# 6. 速率限制
# =====================
@pytest.mark.asyncio
class TestRateLimit:
    async def test_burst_is_throttled(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            router.get("/series/1/extended").respond(
                200,
                json={"status": "success", "data": {"id": 1, "name": "A"}},
            )

            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=4
            ) as client:
                start = time.monotonic()
                # 8 次拉取 → 至少需要 2 个窗口 ~1s
                tasks = [client.get_series_extended(1) for _ in range(8)]
                await asyncio.gather(*tasks)
                elapsed = time.monotonic() - start
            # 至少 0.9s(8 reqs / 4 per s = 2 窗口,留余量)
            assert elapsed >= 0.9, f"限速失效: 8 reqs in {elapsed:.2f}s"
            assert elapsed < 4.0


# =====================
# 7. SourceBase 注册 + TVDBShowSource
# =====================
class TestRegistry:
    def test_tvdb_is_registered(self) -> None:
        assert "tvdb" in list_sources()
        assert get_source("tvdb") is TVDBShowSource


@pytest.mark.asyncio
class TestTVDBShowSource:
    async def test_from_env_missing_credentials(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TVDB_API_KEY", "TVDB_PIN")
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(SourceError, match="未检测到 TVDB 凭据"):
                TVDBShowSource.from_env()

    async def test_from_env_with_credentials(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TVDB_API_KEY", "TVDB_PIN")
        }
        env["TVDB_API_KEY"] = "test-key"
        env["TVDB_PIN"] = "test-pin"
        with patch.dict(os.environ, env, clear=True):
            src = TVDBShowSource.from_env(days_back=2)
            try:
                assert src._client is not None
                assert src._options["days_back"] == 2
            finally:
                await src.aclose()

    async def test_fetch_with_24h_window(self) -> None:
        """端到端:24h 窗口 + 拉更新 + 拉详情 + 字段映射。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            updates = router.get("/updateseries").respond(
                200,
                json={
                    "status": "success",
                    "data": [
                        {"id": 100},
                        {"id": 200},
                    ],
                },
            )
            # /series/100/extended
            router.get("/series/100/extended").respond(
                200,
                json={
                    "status": "success",
                    "data": {
                        "id": 100,
                        "name": "Show A",
                        "firstAired": "2024-01-15",
                        "overview": "An amazing show",
                        "image": "/banners/100.jpg",
                        "siteRating": 8.5,
                        "genre": [{"id": 18, "name": "Drama"}],
                    },
                },
            )
            router.get("/series/200/extended").respond(
                200,
                json={
                    "status": "success",
                    "data": {
                        "id": 200,
                        "name": "Show B",
                        "firstAired": "2023-06-10",
                    },
                },
            )

            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                src = TVDBShowSource(
                    config={"options": {"days_back": 1}}
                )
                src._client = client
                contents = await src.fetch()

            assert len(contents) == 2
            # 验证字段映射
            c100 = next(c for c in contents if c.external_id == "100")
            assert c100.source == "tvdb"
            assert c100.type == "tv"
            assert c100.title == "Show A"
            assert c100.year == 2024
            assert c100.tvdb_id == 100
            assert c100.vote_average == 8.5
            assert c100.genres == ["Drama"]
            c200 = next(c for c in contents if c.external_id == "200")
            assert c200.title == "Show B"
            # 验证 since 用了 24h 前
            req = updates.calls[0].request
            now = int(time.time()) - 24 * 3600
            sent = int(req.url.params["since"])
            assert abs(sent - now) < 5
            assert req.url.params["type"] == "episodes"

    async def test_fetch_empty_updates(self) -> None:
        """没有更新时,fetch 返回空列表,不报错。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            router.get("/updateseries").respond(
                200, json={"status": "success", "data": []}
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                src = TVDBShowSource()
                src._client = client
                contents = await src.fetch()
            assert contents == []

    async def test_fetch_failure_propagates(self) -> None:
        """更新接口全部 500 → 抛 SourceError。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            router.get("/updateseries").respond(500, text="upstream")
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0, max_retries=2
            ) as client:
                src = TVDBShowSource()
                src._client = client
                with pytest.raises(SourceError, match="重试 2 次后仍失败"):
                    await src.fetch()

    async def test_fetch_missing_credentials(self) -> None:
        """未配置 TVDB_API_KEY / TVDB_PIN → SourceError。"""
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TVDB_API_KEY", "TVDB_PIN")
        }
        with patch.dict(os.environ, env, clear=True):
            src = TVDBShowSource()
            with pytest.raises(SourceError, match="未检测到 TVDB 凭据"):
                await src.fetch()

    async def test_fetch_dedupes_across_updates(self) -> None:
        """同一 series ID 在 updates 多次出现 → 只入库一次。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            router.get("/updateseries").respond(
                200,
                json={
                    "status": "success",
                    "data": [
                        {"id": 999},
                        {"id": 999},  # 重复
                    ],
                },
            )
            # 999 被拉两次 — 模拟 respx side_effect
            router.get("/series/999/extended").mock(
                side_effect=[
                    httpx.Response(
                        200,
                        json={
                            "status": "success",
                            "data": {"id": 999, "name": "X"},
                        },
                    ),
                    httpx.Response(
                        200,
                        json={
                            "status": "success",
                            "data": {"id": 999, "name": "X"},
                        },
                    ),
                ]
            )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                src = TVDBShowSource()
                src._client = client
                contents = await src.fetch()
            # 去重后 1 条
            assert len(contents) == 1
            assert contents[0].external_id == "999"

    async def test_fetch_truncates_to_max_series(self) -> None:
        """max_series 限制时只拉前 N 部。"""
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/login").respond(
                200, json={"status": "success", "data": {"token": "t"}}
            )
            router.get("/updateseries").respond(
                200,
                json={
                    "status": "success",
                    "data": [{"id": i} for i in range(1, 6)],  # 5 部
                },
            )
            # 只为前 2 部注册路由,后 3 部会 404
            for i in (1, 2):
                router.get(f"/series/{i}/extended").respond(
                    200,
                    json={
                        "status": "success",
                        "data": {"id": i, "name": f"Show {i}"},
                    },
                )
            async with TVDBClient(
                api_key="k", pin="p", rate_limit_per_second=0
            ) as client:
                src = TVDBShowSource(
                    config={"options": {"max_series": 2}}
                )
                src._client = client
                contents = await src.fetch()
            # 2 条
            assert len(contents) == 2
            ids = {c.external_id for c in contents}
            assert ids == {"1", "2"}


# =====================
# 8. CLI 集成 — 缺配置清晰报错
# =====================
class TestCliIntegration:
    def test_run_once_missing_tvdb_config_clean_error(self) -> None:
        from click.testing import CliRunner

        from cineradar.cli import main

        runner = CliRunner()
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TVDB_API_KEY", "TVDB_PIN")
        }
        with patch.dict(os.environ, env, clear=True):
            result = runner.invoke(main, ["run-once", "--source", "tvdb"])
        # 缺配置 → exit 2(CLI 把 SourceError 视为配置错误)
        assert result.exit_code in (1, 2)
        # 不应暴露 stack trace
        combined = (result.output or "") + (result.stderr or "")
        assert "Traceback" not in combined
        # 错误消息里要有 TVDB 字样 + 申请地址
        assert "TVDB" in combined
        assert "thetvdb.com" in combined

    def test_cli_run_once_help_shows_days_back(self) -> None:
        from click.testing import CliRunner

        from cineradar.cli import main

        runner = CliRunner()
        result = runner.invoke(main, ["run-once", "--help"])
        assert result.exit_code == 0
        assert "--days-back" in result.output
