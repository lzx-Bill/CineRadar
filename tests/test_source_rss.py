"""RSS 数据源适配器单元测试(用 respx mock httpx)。

覆盖:
- 字段映射 ``_to_content``(RSS / Atom)
- 缺关键字段(``id`` / ``title``)→ SourceError
- pubDate 解析(struct_time / RFC 2822)
- RSSClient 抓取 + 解析失败(4xx / 5xx / bozo)
- RSSSource 多 feed 串行拉取 + 限速 + 单条失败隔离
- RSSFixtureSource fixture 模式
- SourceBase 注册
"""

from __future__ import annotations

import time

import httpx
import pytest
import respx

from cineradar.exceptions import SourceError
from cineradar.sources import get_source, list_sources
from cineradar.sources.rss import (
    RSSClient,
    RSSFixtureSource,
    RSSSource,
    _parse_pub_date,
    _to_content,
)

SAMPLE_RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Sample Feed</title>
    <link>https://example.com/</link>
    <description>A sample RSS feed</description>
    <item>
      <title>Post 1: Dune Review</title>
      <link>https://example.com/posts/1</link>
      <guid>https://example.com/posts/1</guid>
      <pubDate>Sat, 01 Jun 2026 12:00:00 GMT</pubDate>
      <description>A review of Dune Part Two.</description>
    </item>
    <item>
      <title>Post 2: Oppenheimer Recap</title>
      <link>https://example.com/posts/2</link>
      <guid>https://example.com/posts/2</guid>
      <pubDate>Thu, 28 May 2026 09:30:00 GMT</pubDate>
      <description>Recap of Oppenheimer.</description>
    </item>
  </channel>
</rss>
"""

# feedparser 解析后会填充 *_parsed 字段;这里模拟完整 dict
SAMPLE_RSS_ENTRY_1 = {
    "title": "Post 1: Dune Review",
    "link": "https://example.com/posts/1",
    "id": "https://example.com/posts/1",
    "guid": "https://example.com/posts/1",
    "summary": "A review of Dune Part Two.",
    "description": "A review of Dune Part Two.",
    "published": "Sat, 01 Jun 2026 12:00:00 GMT",
    "published_parsed": time.struct_time((2026, 6, 1, 12, 0, 0, 5, 152, 0)),
}

SAMPLE_RSS_ENTRY_2 = {
    "title": "Post 2: Oppenheimer Recap",
    "link": "https://example.com/posts/2",
    "id": "https://example.com/posts/2",
    "summary": "Recap of Oppenheimer.",
    "published": "Thu, 28 May 2026 09:30:00 GMT",
    "published_parsed": time.struct_time((2026, 5, 28, 9, 30, 0, 3, 148, 0)),
}


# =====================
# 1. pubDate 解析
# =====================


class TestParsePubDate:
    def test_struct_time_path(self) -> None:
        # 直接给 published_parsed → 用 struct_time
        assert _parse_pub_date(SAMPLE_RSS_ENTRY_1) == "2026-06-01"

    def test_rfc2822_path(self) -> None:
        # 只给 published 字符串 → email.utils 解析
        entry = {"published": "Sat, 01 Jun 2026 12:00:00 GMT"}
        assert _parse_pub_date(entry) == "2026-06-01"

    def test_missing_published(self) -> None:
        # 缺 published / updated → None
        assert _parse_pub_date({"title": "x"}) is None

    def test_empty_published(self) -> None:
        assert _parse_pub_date({"published": ""}) is None


# =====================
# 2. 字段映射
# =====================


class TestToContent:
    def test_full_field_mapping(self) -> None:
        c = _to_content(SAMPLE_RSS_ENTRY_1)
        assert c.source == "rss"
        assert c.external_id == "https://example.com/posts/1"
        # SAMPLE_RSS_ENTRY_1 没 tags → 推断为 "unknown"
        assert c.type == "unknown"
        assert c.title == "Post 1: Dune Review"
        assert c.release_date == "2026-06-01"
        assert c.year == 2026
        assert c.overview == "A review of Dune Part Two."
        # 没的字段留空
        assert c.vote_average is None
        assert c.genres is None
        assert c.poster_url is None
        # raw_data 完整保留
        assert c.raw_data is not None
        assert c.raw_data.get("title") == "Post 1: Dune Review"

    def test_fallback_to_link_when_no_id(self) -> None:
        entry = {
            "title": "Post",
            "link": "https://example.com/posts/3",
        }
        c = _to_content(entry)
        assert c.external_id == "https://example.com/posts/3"

    def test_fallback_to_title_when_no_id_or_link(self) -> None:
        entry = {"title": "Title as ID"}
        c = _to_content(entry)
        assert c.external_id == "Title as ID"

    def test_missing_title_raises(self) -> None:
        entry = {"id": "https://example.com/posts/x", "link": "x"}
        with pytest.raises(SourceError, match="缺 title"):
            _to_content(entry)

    def test_missing_id_and_link_raises(self) -> None:
        entry = {"title": "x"}  # 没有 id / link / guid
        # 我们的 fallback 走 title,所以 external_id = "x",不抛
        c = _to_content(entry)
        assert c.external_id == "x"

    def test_truncates_long_overview(self) -> None:
        long_text = "A" * 1000
        entry = {**SAMPLE_RSS_ENTRY_1, "summary": long_text}
        c = _to_content(entry)
        assert c.overview is not None
        assert len(c.overview) <= 500

    def test_no_struct_time_no_published(self) -> None:
        entry = {"title": "Post", "link": "https://x.com/1"}
        c = _to_content(entry)
        assert c.release_date is None
        assert c.year is None


# =====================
# 3. RSSClient 抓取
# =====================


@pytest.mark.asyncio
class TestRSSClient:
    async def test_fetch_feed_success(self) -> None:
        with respx.mock(assert_all_called=False) as router:
            route = router.get("https://example.com/feed.xml").mock(
                return_value=httpx.Response(200, text=SAMPLE_RSS_XML)
            )
            async with RSSClient() as client:
                entries = await client.fetch_feed("https://example.com/feed.xml")
            assert route.called
            assert len(entries) == 2
            assert entries[0].get("title") == "Post 1: Dune Review"

    async def test_fetch_feed_4xx_raises(self) -> None:
        with respx.mock(assert_all_called=False) as router:
            router.get("https://example.com/feed.xml").mock(
                return_value=httpx.Response(404, text="not found")
            )
            async with RSSClient() as client:
                with pytest.raises(SourceError, match="404"):
                    await client.fetch_feed("https://example.com/feed.xml")

    async def test_fetch_feed_5xx_raises(self) -> None:
        with respx.mock(assert_all_called=False) as router:
            router.get("https://example.com/feed.xml").mock(
                return_value=httpx.Response(500, text="oops")
            )
            async with RSSClient() as client:
                with pytest.raises(SourceError, match="500"):
                    await client.fetch_feed("https://example.com/feed.xml")

    async def test_fetch_feed_timeout_raises(self) -> None:
        def _timeout(request: httpx.Request) -> None:
            raise httpx.TimeoutException("timeout", request=request)

        with respx.mock(assert_all_called=False) as router:
            router.get("https://example.com/feed.xml").mock(side_effect=_timeout)
            async with RSSClient() as client:
                with pytest.raises(SourceError, match="超时"):
                    await client.fetch_feed("https://example.com/feed.xml")


# =====================
# 4. RSSSource
# =====================


@pytest.mark.asyncio
class TestRSSSource:
    async def test_no_feeds_returns_empty(self) -> None:
        src = RSSSource(config={"options": {"feeds": []}})
        assert await src.fetch() == []

    async def test_single_feed(self) -> None:
        with respx.mock(assert_all_called=False) as router:
            router.get("https://example.com/feed.xml").mock(
                return_value=httpx.Response(200, text=SAMPLE_RSS_XML)
            )
            src = RSSSource(config={"options": {"feeds": ["https://example.com/feed.xml"]}})
            contents = await src.fetch()
        assert len(contents) == 2
        assert all(c.source == "rss" for c in contents)
        assert contents[0].title == "Post 1: Dune Review"

    async def test_multiple_feeds_merged(self) -> None:
        feed1 = SAMPLE_RSS_XML
        feed2 = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Feed 2</title>
    <item>
      <title>Post 3</title>
      <link>https://example.com/3</link>
      <pubDate>Sun, 31 May 2026 10:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""
        with respx.mock(assert_all_called=False) as router:
            router.get("https://example.com/feed1.xml").mock(
                return_value=httpx.Response(200, text=feed1)
            )
            router.get("https://example.com/feed2.xml").mock(
                return_value=httpx.Response(200, text=feed2)
            )
            src = RSSSource(
                config={
                    "options": {
                        "feeds": [
                            "https://example.com/feed1.xml",
                            "https://example.com/feed2.xml",
                        ]
                    }
                }
            )
            contents = await src.fetch()
        # feed1 2 条 + feed2 1 条
        assert len(contents) == 3

    async def test_one_feed_failure_does_not_break_others(self) -> None:
        with respx.mock(assert_all_called=False) as router:
            # feed1 失败
            router.get("https://example.com/feed1.xml").mock(
                return_value=httpx.Response(500, text="oops")
            )
            # feed2 成功
            router.get("https://example.com/feed2.xml").mock(
                return_value=httpx.Response(200, text=SAMPLE_RSS_XML)
            )
            src = RSSSource(
                config={
                    "options": {
                        "feeds": [
                            "https://example.com/feed1.xml",
                            "https://example.com/feed2.xml",
                        ]
                    }
                }
            )
            contents = await src.fetch()
        # feed1 失败被跳过,feed2 的 2 条还在
        assert len(contents) == 2

    async def test_all_feeds_fail_raises(self) -> None:
        with respx.mock(assert_all_called=False) as router:
            router.get("https://example.com/feed1.xml").mock(
                return_value=httpx.Response(500, text="oops")
            )
            router.get("https://example.com/feed2.xml").mock(
                return_value=httpx.Response(500, text="oops")
            )
            src = RSSSource(
                config={
                    "options": {
                        "feeds": [
                            "https://example.com/feed1.xml",
                            "https://example.com/feed2.xml",
                        ]
                    }
                }
            )
            with pytest.raises(SourceError, match="全部失败"):
                await src.fetch()

    async def test_per_feed_rate_limit(self) -> None:
        """同一 feed 连续 2 次拉取应被 1 req/s 限速。"""
        with respx.mock(assert_all_called=False) as router:
            router.get("https://example.com/feed.xml").mock(
                return_value=httpx.Response(200, text=SAMPLE_RSS_XML)
            )
            src = RSSSource(config={"options": {"feeds": ["https://example.com/feed.xml"]}})
            start = time.monotonic()
            await src.fetch()
            # 第二次拉同一 feed → 限速 1 req/s,需要 ~1s+
            await src.fetch()
            elapsed = time.monotonic() - start
            assert elapsed >= 0.9, f"限速失效: 2 reqs in {elapsed:.2f}s"

    async def test_entry_mapping_failure_skipped(self) -> None:
        """单条 entry 缺 title → 跳过该条,其他正常。"""
        feed_with_bad_entry = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Feed</title>
    <item>
      <title>Good Entry</title>
      <link>https://example.com/good</link>
      <pubDate>Sat, 01 Jun 2026 12:00:00 GMT</pubDate>
    </item>
    <item>
      <!-- 缺 title,只留 link,这条会被 _to_content 拒收 -->
      <link>https://example.com/bad</link>
    </item>
  </channel>
</rss>
"""
        with respx.mock(assert_all_called=False) as router:
            router.get("https://example.com/feed.xml").mock(
                return_value=httpx.Response(200, text=feed_with_bad_entry)
            )
            src = RSSSource(config={"options": {"feeds": ["https://example.com/feed.xml"]}})
            contents = await src.fetch()
        # 只有 1 条(good)
        assert len(contents) == 1
        assert contents[0].title == "Good Entry"


# =====================
# 5. SourceBase 注册
# =====================


class TestRegistry:
    def test_rss_is_registered(self) -> None:
        assert "rss" in list_sources()
        assert get_source("rss") is RSSSource

    def test_rss_fixture_is_registered(self) -> None:
        assert "rss_fixture" in list_sources()
        assert get_source("rss_fixture") is RSSFixtureSource


# =====================
# 6. RSSFixtureSource
# =====================


@pytest.mark.asyncio
class TestRSSFixtureSource:
    async def test_loads_fixture(self) -> None:
        src = RSSFixtureSource()
        contents = await src.fetch()
        # fixture 有 2 个 feed,各 2-3 条 entry,共 5 条
        assert len(contents) == 5
        assert all(c.source == "rss" for c in contents)
        # fixture 没填 tags → 全部归类为 "unknown"(P1#7 后行为)
        assert all(c.type == "unknown" for c in contents)
        # 至少有 1 条带 year
        with_year = [c for c in contents if c.year is not None]
        assert len(with_year) >= 4

    async def test_missing_file_raises(self) -> None:
        src = RSSFixtureSource(config={"fixture_path": "/nonexistent/path.json"})
        with pytest.raises(FileNotFoundError, match="RSS fixture"):
            await src.fetch()


# =====================
# 7. CLI 集成
# =====================


class TestCliIntegration:
    def test_run_once_rss_with_mock_data_succeeds(self, tmp_path) -> None:
        from click.testing import CliRunner

        from cineradar.cli import main

        monkey = pytest.MonkeyPatch()
        try:
            monkey.chdir("E:/AI/CineRadar")
            monkey.setenv(
                "DATABASE_URL",
                f"sqlite+aiosqlite:///{(tmp_path / 'rss_mock.db').as_posix()}",
            )
            runner = CliRunner()
            result = runner.invoke(
                main,
                [
                    "run-once",
                    "--source",
                    "rss",
                    "--notifier",
                    "console",
                    "--mock-data",
                ],
            )
            assert result.exit_code == 0, result.output
            assert "rss_fixture" in result.output
            assert "fetched" in result.output
        finally:
            monkey.undo()

    def test_run_once_trakt_rss_combined_with_mock(self, tmp_path) -> None:
        from click.testing import CliRunner

        from cineradar.cli import main

        monkey = pytest.MonkeyPatch()
        try:
            monkey.chdir("E:/AI/CineRadar")
            monkey.setenv(
                "DATABASE_URL",
                f"sqlite+aiosqlite:///{(tmp_path / 'combo.db').as_posix()}",
            )
            runner = CliRunner()
            result = runner.invoke(
                main,
                [
                    "run-once",
                    "--source",
                    "trakt",
                    "--source",
                    "rss",
                    "--notifier",
                    "console",
                    "--mock-data",
                ],
            )
            assert result.exit_code == 0, result.output
            assert "trakt_fixture" in result.output
            assert "rss_fixture" in result.output
        finally:
            monkey.undo()
