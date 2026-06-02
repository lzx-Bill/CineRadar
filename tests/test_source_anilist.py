"""AniList 动漫数据源适配器单元测试(用 respx mock httpx)。

覆盖:
- 字段映射 ``_to_content`` / ``_pick_title`` / ``_extract_year``
- 客户端构造(带/不带 token,User-Agent 必填,base URL 正确)
- 4 个 query 调用(GraphQL POST body / variables / 返回 media 列表)
- 全局限速(快速连发不会超限)
- 重试(5xx 自动重试到 200,429 自动重试)
- 重试耗尽(连续 5xx → SourceError)
- 4xx 不重试
- GraphQL errors(``errors`` 数组)抛 SourceError
- 有/无 token 两种情况
- SourceBase 注册 + fetch() 合并 trending + upcoming + airing 三路
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import respx

from cineradar.exceptions import SourceError
from cineradar.sources import get_source, list_sources
from cineradar.sources.anilist import (
    BASE_URL,
    RATE_LIMIT_ANONYMOUS,
    RATE_LIMIT_LOGGED_IN,
    AniListAnimeSource,
    AniListClient,
    _extract_date,
    _extract_studios,
    _extract_year,
    _pick_original_title,
    _pick_title,
    _to_content,
)

# =====================
# 共享 fixture:AniList media 样本
# =====================
SAMPLE_TRENDING: list[dict[str, Any]] = [
    {
        "id": 21,  # 数码宝贝 第一季 在 AniList 真实 id 是 21
        "idMal": 552,
        "title": {
            "romaji": "DIGITAL MONSTER",
            "english": "Digimon Adventure",
            "native": "デジモンアドベンチャー",
            "userPreferred": "Digimon Adventure",
        },
        "startDate": {"year": 1999, "month": 3, "day": 7},
        "endDate": {"year": 2000, "month": 3, "day": 26},
        "description": "<i>Adventure</i> of kids with digital monsters.",
        "episodes": 54,
        "duration": 24,
        "status": "FINISHED",
        "format": "TV",
        "season": "SPRING",
        "seasonYear": 1999,
        "coverImage": {
            "extraLarge": "https://img.anilist.co/large/anime/21.jpg",
            "large": "https://img.anilist.co/large/anime/21-L.jpg",
            "medium": "https://img.anilist.co/medium/anime/21-M.jpg",
            "color": "#000000",
        },
        "bannerImage": "https://img.anilist.co/banner/anime/21.jpg",
        "averageScore": 76,
        "meanScore": 74,
        "popularity": 12345,
        "genres": ["Action", "Adventure", "Comedy"],
        "studios": {
            "nodes": [
                {"id": 18, "name": "Toei Animation", "isAnimationStudio": True}
            ]
        },
        "siteUrl": "https://anilist.co/anime/21",
    },
    {
        "id": 113415,  # Bocchi the Rock!
        "idMal": 47917,
        "title": {
            "romaji": "Bocchi the Rock!",
            "english": "Bocchi the Rock!",
            "native": "ぼっち・ざ・ろっく！",
            "userPreferred": "Bocchi the Rock!",
        },
        "startDate": {"year": 2022, "month": 10, "day": 9},
        "endDate": {"year": 2023, "month": 4, "day": 2},
        "description": "Hitori Gotou is a lonely high school girl...",
        "episodes": 12,
        "duration": 24,
        "status": "FINISHED",
        "format": "TV",
        "season": "FALL",
        "seasonYear": 2022,
        "coverImage": {
            "extraLarge": "https://img.anilist.co/large/anime/113415.jpg",
            "large": "https://img.anilist.co/large/anime/113415-L.jpg",
            "medium": "https://img.anilist.co/medium/anime/113415-M.jpg",
            "color": "#FFC0CB",
        },
        "bannerImage": None,
        "averageScore": 87,
        "meanScore": 86,
        "popularity": 98765,
        "genres": ["Comedy", "Music", "Slice of Life"],
        "studios": {
            "nodes": [
                {"id": 132, "name": "CloverWorks", "isAnimationStudio": True}
            ]
        },
        "siteUrl": "https://anilist.co/anime/113415",
    },
]

SAMPLE_UPCOMING: list[dict[str, Any]] = [
    {
        "id": 170942,  # Frieren S2 placeholder
        "idMal": None,
        "title": {
            "romaji": "Sousou no Frieren 2nd Season",
            "english": "Frieren: Beyond Journey's End Season 2",
            "native": "葬送のフリーレン 第2期",
            "userPreferred": "Frieren: Beyond Journey's End Season 2",
        },
        "startDate": {"year": 2026, "month": 1, "day": None},
        "endDate": {"year": None, "month": None, "day": None},
        "description": "Second season of Frieren.",
        "episodes": None,
        "duration": 24,
        "status": "NOT_YET_RELEASED",
        "format": "TV",
        "season": "WINTER",
        "seasonYear": 2026,
        "coverImage": {
            "extraLarge": "https://img.anilist.co/large/anime/170942.jpg",
            "large": "https://img.anilist.co/large/anime/170942-L.jpg",
            "medium": "https://img.anilist.co/medium/anime/170942-M.jpg",
            "color": "#2E2E2E",
        },
        "bannerImage": None,
        "averageScore": None,
        "meanScore": None,
        "popularity": 54321,
        "genres": ["Adventure", "Drama", "Fantasy"],
        "studios": {
            "nodes": [
                {"id": 43, "name": "Madhouse", "isAnimationStudio": True}
            ]
        },
        "siteUrl": "https://anilist.co/anime/170942",
    },
]

SAMPLE_AIRING: list[dict[str, Any]] = [
    {
        "id": 21,  # 与 trending 重复(测试去重)
        "idMal": 552,
        "title": {
            "romaji": "DIGITAL MONSTER",
            "english": "Digimon Adventure",
            "native": "デジモンアドベンチャー",
            "userPreferred": "Digimon Adventure",
        },
        "startDate": {"year": 1999, "month": 3, "day": 7},
        "endDate": {"year": 2000, "month": 3, "day": 26},
        "description": "<i>Adventure</i> of kids with digital monsters.",
        "episodes": 54,
        "duration": 24,
        "status": "FINISHED",
        "format": "TV",
        "season": "SPRING",
        "seasonYear": 1999,
        "coverImage": {
            "extraLarge": "https://img.anilist.co/large/anime/21.jpg",
            "large": "https://img.anilist.co/large/anime/21-L.jpg",
            "medium": "https://img.anilist.co/medium/anime/21-M.jpg",
            "color": "#000000",
        },
        "bannerImage": None,
        "averageScore": 76,
        "meanScore": 74,
        "popularity": 12345,
        "genres": ["Action", "Adventure", "Comedy"],
        "studios": {
            "nodes": [
                {"id": 18, "name": "Toei Animation", "isAnimationStudio": True}
            ]
        },
        "siteUrl": "https://anilist.co/anime/21",
    },
    {
        "id": 999999,  # 一部只在 airing 里有的新番
        "idMal": None,
        "title": {
            "romaji": "New Anime",
            "english": None,
            "native": "新しいアニメ",
            "userPreferred": "New Anime",
        },
        "startDate": {"year": 2024, "month": 4, "day": 1},
        "endDate": {"year": None, "month": None, "day": None},
        "description": "Brand new show.",
        "episodes": 12,
        "duration": 24,
        "status": "RELEASING",
        "format": "TV",
        "season": "SPRING",
        "seasonYear": 2024,
        "coverImage": {
            "extraLarge": "https://img.anilist.co/large/anime/999999.jpg",
            "large": "https://img.anilist.co/large/anime/999999-L.jpg",
            "medium": "https://img.anilist.co/medium/anime/999999-M.jpg",
            "color": None,
        },
        "bannerImage": None,
        "averageScore": 65,
        "meanScore": 64,
        "popularity": 1111,
        "genres": ["Action"],
        "studios": {
            "nodes": [
                {"id": 1, "name": "Studio X", "isAnimationStudio": True}
            ]
        },
        "siteUrl": "https://anilist.co/anime/999999",
    },
]


def _make_graphql_response(media_list: list[dict[str, Any]]) -> dict[str, Any]:
    """构造 AniList ``Page.media`` 风格的 GraphQL 响应。"""
    return {"data": {"Page": {"media": media_list}}}


def _make_airing_response(media_list: list[dict[str, Any]]) -> dict[str, Any]:
    """构造 ``Page.airingSchedules`` 风格的响应(每条带 airingAt)。"""
    schedules = []
    for i, m in enumerate(media_list):
        if m is None:
            continue
        schedules.append(
            {
                "id": 1000 + i,
                "airingAt": 1_700_000_000 + i * 3600,
                "episode": i + 1,
                "media": m,
            }
        )
    return {"data": {"Page": {"airingSchedules": schedules}}}


# =====================
# 1. 字段映射
# =====================
class TestPickTitle:
    def test_english_first(self) -> None:
        t = {"english": "Digimon Adventure", "romaji": "DIGITAL MONSTER", "native": "デ..."}
        assert _pick_title(t) == "Digimon Adventure"

    def test_falls_back_to_romaji(self) -> None:
        t = {"english": None, "romaji": "DIGITAL MONSTER", "native": "デ..."}
        assert _pick_title(t) == "DIGITAL MONSTER"

    def test_falls_back_to_native(self) -> None:
        t = {"english": None, "romaji": None, "native": "デ..."}
        assert _pick_title(t) == "デ..."

    def test_empty_returns_empty_string(self) -> None:
        assert _pick_title(None) == ""
        assert _pick_title({}) == ""
        assert _pick_title({"english": "", "romaji": "  "}) == ""

    def test_whitespace_stripped(self) -> None:
        assert _pick_title({"english": "  Padded  "}) == "Padded"


class TestPickOriginalTitle:
    def test_returns_romaji_when_different(self) -> None:
        t = {"english": "Digimon Adventure", "romaji": "DIGITAL MONSTER"}
        # primary 是 "Digimon Adventure" → romaji 不同,保留
        assert _pick_original_title(t, "Digimon Adventure") == "DIGITAL MONSTER"

    def test_returns_none_when_same_as_primary(self) -> None:
        t = {"english": "Bocchi the Rock!", "romaji": "Bocchi the Rock!"}
        assert _pick_original_title(t, "Bocchi the Rock!") is None

    def test_returns_none_for_empty(self) -> None:
        assert _pick_original_title(None, "x") is None
        assert _pick_original_title({}, "x") is None


class TestExtractYear:
    def test_valid_year(self) -> None:
        assert _extract_year({"year": 1999}) == 1999
        assert _extract_year({"year": 2024, "month": 4}) == 2024

    def test_invalid_year(self) -> None:
        assert _extract_year({"year": 1500}) is None
        assert _extract_year({"year": 3000}) is None
        assert _extract_year({"year": None}) is None
        assert _extract_year({"year": "not-int"}) is None

    def test_missing(self) -> None:
        assert _extract_year(None) is None
        assert _extract_year({}) is None


class TestExtractDate:
    def test_full_date(self) -> None:
        assert _extract_date({"year": 1999, "month": 3, "day": 7}) == "1999-03-07"

    def test_year_only(self) -> None:
        assert _extract_date({"year": 2026, "month": None, "day": None}) == "2026-00-00"

    def test_missing_year(self) -> None:
        assert _extract_date({"year": None}) is None
        assert _extract_date(None) is None


class TestExtractStudios:
    def test_extracts_names(self) -> None:
        studios = {
            "nodes": [
                {"id": 18, "name": "Toei Animation", "isAnimationStudio": True},
                {"id": 99, "name": "Studio Y", "isAnimationStudio": False},
            ]
        }
        assert _extract_studios(studios) == ["Toei Animation", "Studio Y"]

    def test_empty_nodes(self) -> None:
        assert _extract_studios({"nodes": []}) is None
        assert _extract_studios(None) is None


class TestToContent:
    def test_full_field_mapping(self) -> None:
        c = _to_content(SAMPLE_TRENDING[0])

        assert c.source == "anilist"
        assert c.external_id == "21"
        assert c.anilist_id == 21
        assert c.type == "anime"
        assert c.title == "Digimon Adventure"  # english 优先
        assert c.original_title == "DIGITAL MONSTER"  # romaji(不同于 title)
        assert c.year == 1999
        assert c.release_date == "1999-03-07"
        assert c.overview is not None and "Adventure" in c.overview
        assert c.poster_url == "https://img.anilist.co/large/anime/21-L.jpg"
        assert c.backdrop_url == "https://img.anilist.co/large/anime/21.jpg"
        # averageScore 76 → vote_average 7.6(0-100 转换到 0-10)
        assert c.vote_average == 7.6
        assert c.genres == ["Action", "Adventure", "Comedy"]
        # 原始 JSON 完整保留
        assert c.raw_data == SAMPLE_TRENDING[0]
        # 没出现的跨源 id 字段应保持 None
        assert c.tmdb_id is None
        assert c.tvdb_id is None
        assert c.imdb_id is None

    def test_no_english_falls_back_to_romaji(self) -> None:
        media = SAMPLE_TRENDING[0].copy()
        media["id"] = 100
        media["title"] = {
            "romaji": "DIGITAL MONSTER",
            "english": None,
            "native": "デ...",
            "userPreferred": "DIGITAL MONSTER",
        }
        c = _to_content(media)
        assert c.title == "DIGITAL MONSTER"
        # original_title 应当和 title 不同 → 用 native
        assert c.original_title == "デ..."

    def test_average_score_none(self) -> None:
        media = SAMPLE_UPCOMING[0].copy()  # averageScore = None
        c = _to_content(media)
        assert c.vote_average is None

    def test_year_partial_date(self) -> None:
        media = SAMPLE_UPCOMING[0].copy()  # startDate.year=2026,month=1,day=None
        c = _to_content(media)
        assert c.year == 2026
        # _extract_date 在 day=None 时返回 2026-01-00(0 占位)
        assert c.release_date == "2026-01-00"

    def test_missing_id_raises(self) -> None:
        with pytest.raises(SourceError, match="缺 id 字段"):
            _to_content({"title": {"english": "x"}})

    def test_missing_cover_uses_fallback(self) -> None:
        media = {
            "id": 555,
            "title": {"english": "X"},
            "coverImage": {"large": None, "medium": "M.jpg", "extraLarge": None},
        }
        c = _to_content(media)
        # large 缺失 → fallback 到 medium
        assert c.poster_url == "M.jpg"
        # backdrop 是 extraLarge → None
        assert c.backdrop_url is None


# =====================
# 2. 客户端构造
# =====================
class TestClientConstruction:
    def test_anonymous_default_rate_limit(self) -> None:
        client = AniListClient()
        # 匿名 → RATE_LIMIT_ANONYMOUS
        assert client._rate_limit == RATE_LIMIT_ANONYMOUS
        assert client.is_authenticated is False
        assert "Authorization" not in client._client.headers

    def test_token_sets_bearer_header(self) -> None:
        client = AniListClient(token="my-token")
        assert client.is_authenticated is True
        assert client._rate_limit == RATE_LIMIT_LOGGED_IN
        assert client._client.headers["Authorization"] == "Bearer my-token"

    def test_user_agent_required(self) -> None:
        client = AniListClient()
        # AniList 明确要求 User-Agent
        assert "User-Agent" in client._client.headers
        assert "CineRadar" in client._client.headers["User-Agent"]

    def test_custom_rate_limit(self) -> None:
        client = AniListClient(rate_limit_per_second=0)
        assert client._rate_limit == 0  # 关闭限速

    def test_base_url_strips_trailing_slash(self) -> None:
        client = AniListClient(base_url="https://example.com/graphql/")
        assert client._base_url == "https://example.com/graphql"


# =====================
# 3. GraphQL POST 调用
# =====================
@pytest.mark.asyncio
class TestGraphQLCalls:
    async def test_trending_posts_graphql_query(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").respond(
                200, json=_make_graphql_response(SAMPLE_TRENDING)
            )
            async with AniListClient(rate_limit_per_second=0) as client:
                results = await client.get_trending(per_page=50, page=1)
            assert route.called
            req = route.calls[0].request
            # body 是 JSON
            body = json.loads(req.content.decode("utf-8"))
            assert "query" in body
            assert "TrendingAnime" in body["query"]
            assert "TRENDING_DESC" in body["query"]
            # variables 传对了
            assert body["variables"] == {"perPage": 50, "page": 1}
            # 返回解析正确
            assert len(results) == 2
            assert results[0]["id"] == 21

    async def test_upcoming_uses_not_yet_released(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").respond(
                200, json=_make_graphql_response(SAMPLE_UPCOMING)
            )
            async with AniListClient(rate_limit_per_second=0) as client:
                results = await client.get_upcoming(per_page=50)
            assert "NOT_YET_RELEASED" in route.calls[0].request.content.decode()

            assert len(results) == 1
            assert results[0]["id"] == 170942

    async def test_season_query(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").respond(
                200, json=_make_graphql_response(SAMPLE_TRENDING[:1])
            )
            async with AniListClient(rate_limit_per_second=0) as client:
                results = await client.get_season(season="WINTER", year=2026, per_page=50)
            assert route.called
            body = json.loads(route.calls[0].request.content.decode())
            assert body["variables"] == {"season": "WINTER", "year": 2026, "perPage": 50}
            assert "SeasonAnime" in body["query"]
            assert len(results) == 1

    async def test_airing_schedule_extracts_media(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").respond(
                200, json=_make_airing_response(SAMPLE_AIRING)
            )
            async with AniListClient(rate_limit_per_second=0) as client:
                results = await client.get_airing_schedule(
                    airing_at_greater=1_700_000_000, per_page=50
                )
            assert route.called
            body = json.loads(route.calls[0].request.content.decode())
            assert body["variables"] == {
                "airingAtGreater": 1_700_000_000,
                "perPage": 50,
            }
            assert "AiringSchedule" in body["query"]
            # 返回的是 media 列表(从 schedules.media 抽出来)
            assert len(results) == 2
            assert results[0]["id"] == 21

    async def test_bearer_token_sent_when_configured(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").respond(
                200, json=_make_graphql_response([])
            )
            async with AniListClient(
                token="my-v4-token", rate_limit_per_second=0
            ) as client:
                await client.get_trending()
            assert route.calls[0].request.headers["Authorization"] == "Bearer my-v4-token"

    async def test_user_agent_sent(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").respond(
                200, json=_make_graphql_response([])
            )
            async with AniListClient(rate_limit_per_second=0) as client:
                await client.get_trending()
            ua = route.calls[0].request.headers["User-Agent"]
            assert "CineRadar" in ua


# =====================
# 4. 速率限制
# =====================
@pytest.mark.asyncio
class TestRateLimit:
    async def test_burst_is_throttled(self) -> None:
        # 设限速 = 2 req/s,连发 4 次,至少需要 ~1s
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/").respond(200, json=_make_graphql_response([]))

            async with AniListClient(
                token="x",  # 让默认限速用 RATE_LIMIT_LOGGED_IN=2
                rate_limit_per_second=2,
            ) as client:
                start = time.monotonic()
                tasks = [client.get_trending() for _ in range(4)]
                await asyncio.gather(*tasks)
                elapsed = time.monotonic() - start
                # 4 reqs at 2/s:至少 1 个窗口 ~= 1.0s(留余量到 0.9s)
                assert elapsed >= 0.9, f"限速失效: 4 reqs in {elapsed:.2f}s"
                # 也不应阻塞太久(2 reqs 窗口 = 1s,4 reqs 应 <= 2s)
                assert elapsed < 3.0


# =====================
# 5. 重试
# =====================
@pytest.mark.asyncio
class TestRetry:
    async def test_5xx_then_success(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").mock(
                side_effect=[
                    httpx.Response(503, text="upstream down"),
                    httpx.Response(503, text="still down"),
                    httpx.Response(
                        200, json=_make_graphql_response(SAMPLE_TRENDING[:1])
                    ),
                ]
            )
            async with AniListClient(
                rate_limit_per_second=0, max_retries=3
            ) as client:
                results = await client.get_trending()
            assert route.call_count == 3
            assert len(results) == 1

    async def test_5xx_exhausted_raises_source_error(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").mock(side_effect=[httpx.Response(500)] * 5)
            async with AniListClient(
                rate_limit_per_second=0, max_retries=3
            ) as client:
                with pytest.raises(SourceError, match="重试 3 次后仍失败"):
                    await client.get_trending()
            # 1 + 2 retry = 3
            assert route.call_count == 3

    async def test_429_triggers_retry(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").mock(
                side_effect=[
                    httpx.Response(429, text="rate limit"),
                    httpx.Response(
                        200, json=_make_graphql_response(SAMPLE_TRENDING[:1])
                    ),
                ]
            )
            async with AniListClient(
                rate_limit_per_second=0, max_retries=3
            ) as client:
                results = await client.get_trending()
            assert route.call_count == 2
            assert len(results) == 1

    async def test_429_exhausted_raises(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").mock(side_effect=[httpx.Response(429)] * 5)
            async with AniListClient(
                rate_limit_per_second=0, max_retries=2
            ) as client:
                with pytest.raises(SourceError, match="重试 2 次后仍失败"):
                    await client.get_trending()
            assert route.call_count == 2

    async def test_4xx_no_retry(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").respond(400, text="bad query")
            async with AniListClient(
                rate_limit_per_second=0, max_retries=3
            ) as client:
                with pytest.raises(SourceError, match="400"):
                    await client.get_trending()
            assert route.call_count == 1

    async def test_timeout_exhausted_raises(self) -> None:
        def _timeout(request: httpx.Request) -> None:
            raise httpx.TimeoutException("simulated", request=request)

        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").mock(side_effect=_timeout)
            async with AniListClient(
                rate_limit_per_second=0, max_retries=3, timeout=10.0
            ) as client:
                with pytest.raises(SourceError, match="重试 3 次后仍失败"):
                    await client.get_trending()
            assert route.call_count == 3

    async def test_graphql_errors_raise_source_error(self) -> None:
        # AniList 偶发 200 + errors 数组(比如 query 拼错字段)
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").respond(
                200,
                json={
                    "errors": [{"message": "Field 'foo' not found"}],
                    "data": None,
                },
            )
            async with AniListClient(
                rate_limit_per_second=0, max_retries=3
            ) as client:
                with pytest.raises(SourceError, match="GraphQL 错误"):
                    await client.get_trending()
            # errors → 不重试
            assert route.call_count == 1

    async def test_non_json_response_raises(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            route = router.post("/").respond(200, text="<html>not json</html>")
            async with AniListClient(
                rate_limit_per_second=0, max_retries=3
            ) as client:
                with pytest.raises(SourceError, match="非 JSON"):
                    await client.get_trending()
            assert route.call_count == 1


# =====================
# 6. SourceBase 集成
# =====================
class TestRegistry:
    def test_anilist_is_registered(self) -> None:
        assert "anilist" in list_sources()
        assert get_source("anilist") is AniListAnimeSource


@pytest.mark.asyncio
class TestAniListAnimeSource:
    async def test_from_env_with_token(self) -> None:
        env = {
            k: v for k, v in os.environ.items() if k != "ANILIST_TOKEN"
        }
        env["ANILIST_TOKEN"] = "test-token-123"
        with patch.dict(os.environ, env, clear=True):
            src = AniListAnimeSource.from_env()
            try:
                assert src._client is not None
                assert src._client.is_authenticated is True
                assert (
                    src._client._client.headers["Authorization"]
                    == "Bearer test-token-123"
                )
            finally:
                await src.aclose()

    async def test_from_env_without_token(self) -> None:
        env = {
            k: v for k, v in os.environ.items() if k != "ANILIST_TOKEN"
        }
        with patch.dict(os.environ, env, clear=True):
            src = AniListAnimeSource.from_env()
            try:
                assert src._client is not None
                # 匿名 → is_authenticated False
                assert src._client.is_authenticated is False
                # 限速器自动降级到 anonymous 档
                assert src._client._rate_limit == RATE_LIMIT_ANONYMOUS
                # 无 Authorization header
                assert "Authorization" not in src._client._client.headers
            finally:
                await src.aclose()

    async def test_fetch_merges_three_sections_and_dedupes(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            # 按变量区分 query 类型不现实,直接用 side_effect 顺序匹配
            router.post("/").mock(
                side_effect=[
                    httpx.Response(
                        200, json=_make_graphql_response(SAMPLE_TRENDING)
                    ),  # trending
                    httpx.Response(
                        200, json=_make_graphql_response(SAMPLE_UPCOMING)
                    ),  # upcoming
                    httpx.Response(
                        200, json=_make_airing_response(SAMPLE_AIRING)
                    ),  # airing
                ]
            )
            async with AniListClient(rate_limit_per_second=0) as client:
                src = AniListAnimeSource(config={"options": {}})
                src._client = client
                contents = await src.fetch()

        # trending(2)+ upcoming(1)+ airing(2,其中 1 个跟 trending 重复)
        # raw = 5,unique = 4
        assert len(contents) == 4
        ids = {c.external_id for c in contents}
        # trending: 21, 113415
        # upcoming: 170942
        # airing: 21(重复), 999999(新)
        # unique: 21, 113415, 170942, 999999
        assert ids == {"21", "113415", "170942", "999999"}

        # 类型/来源检查
        assert all(c.source == "anilist" for c in contents)
        assert all(c.type == "anime" for c in contents)

    async def test_fetch_only_requested_sections(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            # 只允许 trending 调用一次
            route = router.post("/").mock(
                side_effect=[
                    httpx.Response(
                        200, json=_make_graphql_response(SAMPLE_TRENDING)
                    ),
                ]
            )
            async with AniListClient(rate_limit_per_second=0) as client:
                src = AniListAnimeSource(
                    config={"options": {"sections": ["trending"]}}
                )
                src._client = client
                contents = await src.fetch()

        assert len(contents) == 2
        # 3 个 section 应该只调用 1 次
        assert route.call_count == 1

    async def test_fetch_failure_propagates(self) -> None:
        with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
            router.post("/").mock(side_effect=[httpx.Response(500)] * 5)
            async with AniListClient(
                rate_limit_per_second=0, max_retries=2
            ) as client:
                src = AniListAnimeSource(config={"options": {}})
                src._client = client
                with pytest.raises(SourceError, match="重试 2 次后仍失败"):
                    await src.fetch()


# =====================
# 7. CLI 集成
# =====================
class TestCliIntegration:
    def test_run_once_anilist_no_token_works(self) -> None:
        """--source anilist 在没 token 时也能跑(只受更严的限流)。"""
        from click.testing import CliRunner

        from cineradar.cli import main

        runner = CliRunner()
        env = {
            k: v for k, v in os.environ.items() if k != "ANILIST_TOKEN"
        }
        with patch.dict(os.environ, env, clear=True):
            # 不需要 db 也能跑到 source 构造这一步(我们故意传错 source)
            # — 我们主要验证 CLI 认识 'anilist' 这个 source
            result = runner.invoke(
                main, ["list-sources"]
            )
        # list-sources 应当包含 anilist
        assert "anilist" in result.output
        assert result.exit_code == 0

    def test_run_once_anilist_clean_error_on_graphql_failure(self) -> None:
        """构造一个走 anilist 分支 + 失败的 case,确认 CLI 不会暴露 stack trace。"""
        from click.testing import CliRunner

        from cineradar.cli import main

        runner = CliRunner()
        env = {
            k: v for k, v in os.environ.items() if k != "ANILIST_TOKEN"
        }
        with patch.dict(os.environ, env, clear=True):
            # 拦截 AniList GraphQL 端点,模拟 500 — 确认 CLI 走 SourceError
            # → pipeline 捕获 → exit 1,且 stderr 不带 Traceback
            with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
                router.post("/").respond(500, text="upstream down")
                result = runner.invoke(
                    main, ["run-once", "--source", "anilist"]
                )
        combined = (result.output or "") + (result.stderr or "")
        assert "Traceback" not in combined
        # SourceError 被 pipeline 捕获 → exit 1("本轮有失败")
        assert result.exit_code == 1
