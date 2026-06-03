"""CineRadar RSS 兜底数据源适配器(v0.7 实装)。

提供两个公开的类:

- :class:`RSSClient`  — 底层 ``feedparser`` 包装(同步),负责解析 + 字段映射
  + 单条容错(单条 feed 失败不影响其他 feed)。
- :class:`RSSSource`  — 继承 :class:`SourceBase`,在 :meth:`fetch` 中
  并发拉所有配置的 feed → 合并 → 转换为 :class:`Content` 列表。

设计目标
--------
RSS 是 CineRadar 的"兜底源" — TMDB / TVDB / AniList / Trakt 覆盖不到的
长尾内容(博客 / 资讯站 / 字幕组 / 公告频道),通过 RSS 也能拉到。
本适配器**不承担内容质量责任**(RSS 源千差万别,字段格式不统一),
设计上偏向"宽容" — 解析失败 / 字段缺失的条目单条跳过,只把能用的内容
进 pipeline;订阅规则在 pipeline 端再过滤,这样 RSS 内容质量可以
逐步通过订阅规则收紧。

签名
----
RSS 没有跨源 ID 字段,只能用 ``title + pubDate`` 算 signature(参考
``cineradar.dedup.compute_signature`` 的 fallback 路径)。在
``_to_content`` 里我们把 pubDate 塞进 ``release_date`` 字段,让 dedup
引擎能正常按 title|year|type 哈希。

限速
----
每个 feed 1 req/s(``asyncio.Semaphore`` + sleep) — RSS 源通常托管在
博客 / WordPress,无脑并发容易被 WAF 拦。1 req/s 已经是温和限制。
单 feed 内的多条 entry 共享一次 HTTP 请求(feedparser 一锅端)。

错误隔离
--------
- **单 feed 解析失败**:不影响其他 feed,只 log warning
- **单 entry 字段缺失**:跳过该 entry,不影响其他 entry
- **整批 feed 全失败**:抛 :class:`SourceError`(上层 pipeline 会捕获)
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar

import feedparser
import httpx

from cineradar.db_models import Content
from cineradar.exceptions import SourceError
from cineradar.logger import get_logger
from cineradar.sources.base import SourceBase, register_source

_log = get_logger("cineradar.sources.rss")


# ---- 常量 ----
TIMEOUT_SECONDS: float = 15.0
RATE_LIMIT_PER_SECOND: float = 1.0  # 每 feed 1 req/s

# API key 缺失时的统一错误消息(本 source 不需要 key,只是占位)
_DEFAULT_USER_AGENT: str = "CineRadar/0.7 (+https://github.com/cineradar/cineradar)"

# 兜底 fixture 路径
DEFAULT_FIXTURE_PATH: str = "src/cineradar/fixtures/rss_feeds.json"


# ---- type 推断 ----
# Content.type 的合法值集合。RSS 字段映射阶段如果无法识别 type,统一
# 填 ``"unknown"``;RSS 之外的 source 不会进这条路径,不会被污染。
RSS_TYPE_VALUES: tuple[str, ...] = ("movie", "tv", "anime", "documentary", "short", "unknown")

# iTunes Podcasts 词表映射:对 entry.tags[].term 做小写包含匹配。
# 为什么是 iTunes?Podcast 生态里 iTunes category 是事实标准(几乎所有
# 影视 / 资讯 / 字幕组 RSS feed 都借这套分类),feedparser 也已把
# ``<itunes:category>`` / ``<dc:subject>`` / ``<media:category>`` /
# ``<category>`` 全部归一化到 ``entry.tags``,我们只对 term 字符串做一次
# 包含匹配,简单稳,够用。复杂 NLP 推理超出本任务范围。
#
# 关键顺序:``"tv"`` 必须排在 ``"movie"`` 前面 — iTunes 父类 "TV & Film"
# 包含 "film" 子串,排在前面会被 "movie" 的 "film" 关键词误命中;
# 把 "tv" 放第一,先吃下 "tv" 子串("tv & film" / "tv shows" 等)。
_TYPE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "tv": ("tv", "shows", "television", "tv & film"),
    "movie": ("movie", "movies", "film", "films"),
    "anime": ("anime", "animation", "animated"),
    "documentary": ("documentary", "doc", "nonfiction", "non-fiction", "news"),
    "short": ("short", "shorts", "short film", "short films", "trailer"),
}


def _infer_type_from_tags(tags: list[dict[str, Any]] | None) -> str:
    """从 feedparser 的 ``entry.tags`` 推断 Content.type。

    Args:
        tags: ``entry.get("tags")`` 列表(每项 ``{"term": str, "scheme": str, "label": str}``);
            缺失或为空 → 直接返回 ``"unknown"``。

    Returns:
        第一个匹配的 type 字符串(``movie`` / ``tv`` / ``anime`` /
        ``documentary`` / ``short``);都不命中 → ``"unknown"``。

    Notes:
        - 大小写不敏感。
        - 标签按**倒序**遍历(子类先于父类匹配),这跟 iTunes Podcasts 的
          嵌套 category 表示形式对齐:一条 entry 通常有
          ``[{"term": "TV & Film"}, {"term": "Documentary"}]`` 两个
          tag,我们想命中更具体的 "Documentary" 而不是父类 "TV & Film"。
        - 同一个 tag 内,取**最长匹配关键词**对应的 type — 防止
          ``"short films"`` 被 ``"film"`` 错配到 ``movie``(因为
          ``"short"`` 关键词更长,胜出)。
        - 这里返回的字符串都符合 :data:`RSS_TYPE_VALUES`。
    """
    if not tags:
        return "unknown"
    # 倒序遍历:子类(更具体的 term)优先于父类
    for tag in reversed(tags):
        if not isinstance(tag, dict):
            continue
        term = tag.get("term")
        if not isinstance(term, str):
            continue
        normalized = term.strip().lower()
        if not normalized:
            continue
        # 收集这个 term 里所有命中的关键词 + 类型,选关键词最长的胜出
        best_kw_len = -1
        best_type = ""
        for type_name, keywords in _TYPE_KEYWORDS.items():
            for kw in keywords:
                if kw in normalized and len(kw) > best_kw_len:
                    best_kw_len = len(kw)
                    best_type = type_name
        if best_type:
            return best_type
    return "unknown"


# ---- RSS 客户端 ----
class RSSClient:
    """RSS/Atom feed 异步客户端(基于 httpx + feedparser)。

    职责:

    1. 持有 ``httpx.AsyncClient``(由调用方 ``aclose`` 释放)
    2. 拉单条 feed 文本 → feedparser 解析 → 返回 list[dict]
    3. 解析 / 抓取错误包成 :class:`SourceError`,但**单条 entry 的字段
       缺失不抛** — 留给 ``_to_content`` 决定要不要落库
    """

    def __init__(
        self,
        *,
        timeout: float = TIMEOUT_SECONDS,
        user_agent: str = _DEFAULT_USER_AGENT,
    ) -> None:
        self._timeout = timeout
        self._user_agent = user_agent
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={
                "User-Agent": user_agent,
                "Accept": "application/rss+xml, application/atom+xml, "
                "application/xml;q=0.9, */*;q=0.8",
            },
        )

    async def fetch_feed(self, url: str) -> list[dict[str, Any]]:
        """拉一条 RSS / Atom feed,返回 ``list[dict]``(每条 entry 一个 dict)。

        抓取失败 / 解析失败 → 抛 :class:`SourceError`(由上层决定要不要跳过)。
        """
        try:
            resp = await self._client.get(url)
        except httpx.TimeoutException as e:
            raise SourceError(f"RSS feed 抓取超时: {url} ({e})") from e
        except httpx.HTTPError as e:
            raise SourceError(f"RSS feed 抓取失败: {url} ({e})") from e

        if resp.status_code >= 400:
            raise SourceError(
                f"RSS feed 返回 {resp.status_code}: {url} (body[:200]={resp.text[:200]!r})"
            )

        # feedparser 不抛异常(失败时返回 bozo=1 + bozo_exception),我们容忍
        parsed = feedparser.parse(resp.text)

        # 关键字段缺失 → 视为整条 feed 解析失败
        if not getattr(parsed, "entries", None):
            bozo = getattr(parsed, "bozo", False)
            bozo_exc = getattr(parsed, "bozo_exception", None)
            if bozo:
                raise SourceError(f"RSS feed 解析失败: {url} (bozo={bozo_exc})")
            # 没 entries 也算失败(空 feed)
            return []

        out: list[dict[str, Any]] = []
        for entry in parsed.entries:
            if isinstance(entry, dict):
                out.append(entry)
        return out

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> RSSClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


# ---- 字段映射 ----
def _parse_pub_date(entry: dict[str, Any]) -> str | None:
    """把 feedparser 的 ``published`` / ``updated`` 解析成 ``YYYY-MM-DD`` 字符串。

    RSS 用 RFC 2822(``"Sat, 02 Jun 2026 12:00:00 GMT"``),Atom 用 ISO 8601。
    feedparser 通常已经把 ``published_parsed`` / ``updated_parsed`` 解析成
    ``time.struct_time``;优先用这个(避免 RFC 解析的边界情况)。
    """
    # 优先用 *_parsed(time.struct_time)
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        st = entry.get(key)
        if st is not None:
            try:
                dt = datetime(*st[:6])  # struct_time → datetime
                return dt.strftime("%Y-%m-%d")
            except (TypeError, ValueError):
                continue
    # 退化:用 email.utils 解析 RFC 2822
    for key in ("published", "updated", "created"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.strip():
            try:
                dt = parsedate_to_datetime(raw)
                if dt is not None:
                    return dt.strftime("%Y-%m-%d")
            except (TypeError, ValueError):
                continue
    return None


def _to_content(entry: dict[str, Any], *, source: str = "rss") -> Content:
    """把一条 RSS entry dict 映射成 :class:`Content`。

    关键映射:

    - ``id``(或 ``link`` 或 ``guid``)→ ``external_id``
    - ``title`` → ``title``
    - ``summary`` / ``description`` → ``overview``
    - ``link`` → ``raw_data``(不直接进 Content)
    - ``published_parsed`` / ``updated_parsed`` → ``release_date``(ISO)
    - ``tags``(iTunes / dc:subject / media:category / 普通 ``<category>``
      都被 feedparser 归一化到这里)→ :func:`_infer_type_from_tags` 推断
      Content.type(``movie`` / ``tv`` / ``anime`` / ``documentary`` /
      ``short`` / ``unknown``)。

    Notes
    -----
    早期版本(v0.7)硬编码 ``type="movie"``,导致订阅规则的 ``type_filter``
    无法跟 RSS 匹配 — 这是 P1#7 修的痛点。现在按 iTunes 词表推断:
    命中 → 对应 type;不命中 → ``"unknown"``(订阅规则可按 source: rss
    过滤未知类型)。
    """
    # 1) external_id
    ext_id_raw = entry.get("id") or entry.get("guid") or entry.get("link") or entry.get("title")
    if not ext_id_raw or not isinstance(ext_id_raw, str):
        raise SourceError(f"RSS entry 缺 id/link/title: {entry!r}")
    external_id = ext_id_raw.strip() or "unknown"

    # 2) title
    title_raw = entry.get("title")
    title = str(title_raw).strip() if isinstance(title_raw, str) else ""
    if not title:
        raise SourceError(f"RSS entry 缺 title: {entry!r}")

    # 3) overview
    overview_raw = entry.get("summary") or entry.get("description")
    overview: str | None = None
    if isinstance(overview_raw, str) and overview_raw.strip():
        # RSS 描述常带 HTML 标签;截到 500 字符避免占用太多 raw_data 空间
        text = overview_raw.strip()
        overview = text[:500] if len(text) > 500 else text

    # 4) release_date
    release_date = _parse_pub_date(entry)

    # 5) type:从 tags 推断,无法识别 → "unknown"
    raw_tags = entry.get("tags")
    inferred_type = _infer_type_from_tags(raw_tags) if isinstance(raw_tags, list) else "unknown"

    return Content(
        source=source,
        external_id=external_id,
        # RSS type 从 tags 推断;兜底 "unknown"(订阅规则按 source 过滤)
        type=inferred_type,
        title=title,
        original_title=None,
        year=(int(release_date[:4]) if release_date and release_date[:4].isdigit() else None),
        overview=overview,
        poster_url=None,
        backdrop_url=None,
        vote_average=None,
        genres=None,
        release_date=release_date,
        raw_data=entry,
    )


# ---- SourceBase 包装 ----
@register_source
class RSSSource(SourceBase):
    """RSS 兜底数据源:拉 ``config.sources.rss.options.feeds`` 列表里的所有
    feed,合并为 :class:`Content` 列表。

    Options(在 ``config.sources.rss.options`` 下)
    -----------------------------------------------
    feeds : list[str], default ``[]``
        feed URL 列表(支持 http / https)。
    fixture_path : str, optional
        强制走 fixture(用于 --mock-data / 测试);优先级高于 feeds。
    type : str, default ``"movie"``
        所有 RSS entry 共享的 ``type`` 字段(没可靠字段判断是 movie /
        tv / anime);订阅规则可按 ``source: rss`` 单独过滤。
    """

    name: ClassVar[str] = "rss"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        opts: dict[str, Any] = {}
        if config is not None:
            if hasattr(config, "options") and isinstance(config.options, dict):
                opts = dict(config.options)
            elif isinstance(config, dict):
                opts = dict(config.get("options", {}))
        self._options = opts
        self._client: RSSClient | None = None

    async def _ensure_client(self) -> RSSClient:
        if self._client is None:
            self._client = RSSClient()
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ---- 内部限速 ----
    _last_fetch_at: ClassVar[dict[str, float]] = {}
    _rate_lock: ClassVar[asyncio.Lock] = asyncio.Lock()

    async def _respect_per_feed_rate_limit(self, url: str) -> None:
        """每个 feed 1 req/s(同一 URL)。"""
        if RATE_LIMIT_PER_SECOND <= 0:
            return
        async with self._rate_lock:
            now = asyncio.get_event_loop().time()
            last = self._last_fetch_at.get(url, 0.0)
            elapsed = now - last
            min_interval = 1.0 / RATE_LIMIT_PER_SECOND
            if elapsed < min_interval:
                sleep_for = min_interval - elapsed
                _log.debug("rss.rate_limit_sleep", url=url, sleep=round(sleep_for, 2))
                await asyncio.sleep(sleep_for)
            self._last_fetch_at[url] = asyncio.get_event_loop().time()

    # ---- 核心 ----
    async def fetch(self) -> list[Content]:
        """拉所有配置的 feed → 合并去重 → 返回 Content 列表。

        单 feed 解析失败:打 warning,跳过该 feed(不影响其他)。
        全部 feed 失败:抛 :class:`SourceError`。
        """
        opts = self._options
        feeds_raw = opts.get("feeds", [])
        if not isinstance(feeds_raw, list) or not feeds_raw:
            _log.info("rss.no_feeds_configured")
            return []
        feeds: list[str] = [str(f).strip() for f in feeds_raw if str(f).strip()]
        if not feeds:
            _log.info("rss.no_feeds_configured")
            return []

        client = await self._ensure_client()
        results: list[Content] = []
        errors: list[str] = []

        # 串行拉(每 feed 1 req/s,串行也够用;并发可能让博客 WAF 拦)
        for url in feeds:
            try:
                await self._respect_per_feed_rate_limit(url)
                entries = await client.fetch_feed(url)
            except SourceError as e:
                msg = f"feed {url}: {e}"
                _log.warning("rss.feed_failed", url=url, error=str(e))
                errors.append(msg)
                continue

            for entry in entries:
                try:
                    c = _to_content(entry, source="rss")
                except SourceError as e:
                    _log.warning(
                        "rss.entry_mapping_failed", url=url, error=str(e), title=entry.get("title")
                    )
                    continue
                results.append(c)

        if not results and errors:
            # 全部失败:升级为顶层 SourceError
            raise SourceError(f"RSS 拉取 {len(feeds)} 个 feed 全部失败: {errors[:3]}")

        # 按 external_id 去重(同一 feed 内的重复 + 跨 feed 重复都可能)
        seen: set[str] = set()
        contents: list[Content] = []
        for c in results:
            if c.external_id in seen:
                continue
            seen.add(c.external_id)
            contents.append(c)

        _log.info(
            "rss.fetch_done",
            feeds=len(feeds),
            total=len(results),
            unique=len(contents),
            errors=len(errors),
        )
        return contents


# ============================================================
# RSSFixtureSource — 给 --mock-data / 集成测试用
# ============================================================


@register_source
class RSSFixtureSource(SourceBase):
    """从 fixture JSON 读 RSS 数据的伪 source。

    fixture 路径: ``src/cineradar/fixtures/rss_feeds.json``。
    文件结构::

        {
            "feeds": [
                {
                    "url": "https://example.com/feed.xml",
                    "entries": [
                        {"title": "...", "link": "...", "summary": "...",
                         "published": "Sat, 02 Jun 2026 12:00:00 GMT"},
                        ...
                    ]
                },
                ...
            ]
        }

    注:本类**不做**内部去重,让流水线层的 :class:`Deduplicator` 处理。
    """

    name: ClassVar[str] = "rss_fixture"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        import os
        from pathlib import Path

        path_str: str | None = None
        if config is not None:
            if isinstance(config, dict):
                path_str = config.get("fixture_path")
            elif hasattr(config, "options") and isinstance(config.options, dict):
                path_str = config.options.get("fixture_path")
        if not path_str:
            path_str = os.environ.get("CINERADAR_RSS_FIXTURE")
        if not path_str:
            # rss.py 在 sources/ 下,fixture 在上一层的 fixtures/
            here = Path(__file__).resolve().parent.parent
            path_str = str(here / "fixtures" / "rss_feeds.json")
        self._path = Path(path_str)

    async def fetch(self) -> list[Content]:
        """读取 fixture JSON 并转换为 :class:`Content` 列表(不内部去重)。"""
        import json

        if not self._path.is_file():
            raise FileNotFoundError(
                f"RSS fixture 文件不存在: {self._path}\n"
                f"  提示:fixture 应放在 src/cineradar/fixtures/rss_feeds.json"
            )

        with self._path.open("r", encoding="utf-8") as f:
            payload = json.load(f)

        if not isinstance(payload, dict) or "feeds" not in payload:
            raise ValueError(f"fixture {self._path} 格式错误:期望 {{'feeds': [...]}}")

        feeds = payload["feeds"]
        if not isinstance(feeds, list):
            raise ValueError(f"fixture {self._path}.feeds 不是列表")

        contents: list[Content] = []
        for feed in feeds:
            if not isinstance(feed, dict):
                continue
            for entry in feed.get("entries") or []:
                if isinstance(entry, dict):
                    try:
                        contents.append(_to_content(entry, source="rss"))
                    except SourceError as e:
                        _log.warning(
                            "rss.fixture_entry_skipped", error=str(e), title=entry.get("title")
                        )
                        continue
        return contents


__all__ = [
    "RSSClient",
    "RSSSource",
    "RSSFixtureSource",
    "TIMEOUT_SECONDS",
    "RSS_TYPE_VALUES",
    "_infer_type_from_tags",
]
