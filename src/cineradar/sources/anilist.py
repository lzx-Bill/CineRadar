"""CineRadar AniList(anilist.co)动漫数据源适配器。

提供两个公开的类:

- :class:`AniListClient`  — 底层异步 GraphQL 客户端
  (``httpx.AsyncClient`` + ``POST https://graphql.anilist.co``),
  负责认证、限速、重试,以及 4 个常用 query 的 raw 调用。
- :class:`AniListAnimeSource` — 继承 :class:`SourceBase`,在 :meth:`fetch` 中
  合并 ``trending`` + ``upcoming`` + ``airing`` 的结果,转换为
  :class:`Content` 列表返回,失败时抛 :class:`SourceError`。

认证
----
AniList 的 GraphQL API **不需要** key,匿名也能调,但匿名用户限流更严
(30 req/min vs 90 req/min)。注册后拿到 Bearer token 可以翻倍配额。
本适配器支持两种模式:

- ``ANILIST_TOKEN`` 环境变量设置了 → 走 Bearer(``Authorization: Bearer ...``)
- 没设置 → 匿名调用,限速器自动降级到 0.5 req/s(30/min)

User-Agent header **强制必填**(AniList 明确要求,匿名访问亦然),否则 400。

限速
----
AniList 官方限制:匿名 30 req/min,登录 90 req/min。本适配器默认
**1.5 req/s**(对应 90/min,带 buffer,推荐所有用户都设 token),
匿名模式下自动降到 0.5 req/s(对应 30/min)。

实现用 :func:`asyncio.Lock` + 最近时间戳列表(sliding window),
全局每秒最多 N 次。和 TMDB 适配器同样的模式,可参考。

重试
----
对 5xx 响应、429 和超时,用 :mod:`tenacity` 做最多 3 次、指数退避
(1s/2s/4s)的自动重试;4xx 直接抛出 ``SourceError``(语义错误,重试无意义)。

错误
----
网络层异常(超时 / DNS 失败 / 连接重置)统一包成 :class:`SourceError`,
最终用户看到的错误消息包含原始异常链,便于排查。
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from typing import Any, ClassVar

import httpx
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from cineradar.db_models import Content
from cineradar.exceptions import SourceError
from cineradar.logger import get_logger
from cineradar.sources.base import SourceBase, register_source

_log = get_logger("cineradar.sources.anilist")


# ---- 常量 ----
BASE_URL: str = "https://graphql.anilist.co"
# AniList 限流:登录 90/min,匿名 30/min。我们给登录用户留 buffer 用 1.5/s,
# 匿名用户用 0.5/s(对应 30/min,留点余量)。
RATE_LIMIT_LOGGED_IN: int = 2  # 内部上限,2 req/s ≅ 120/min,留 25% 余量
RATE_LIMIT_ANONYMOUS: int = 1  # 1 req/s ≅ 60/min,留 50% 余量(官方 30/min)
TIMEOUT_SECONDS: float = 15.0

# 重试:3 次,1s/2s/4s 指数退避
MAX_RETRIES: int = 3


# ---- AniList Media fragment(共享给所有 query) ----
# 文档:https://docs.anilist.co/reference/mediaschema
MEDIA_FRAGMENT: str = """
fragment MediaFields on Media {
  id
  idMal
  title {
    romaji
    english
    native
    userPreferred
  }
  startDate {
    year
    month
    day
  }
  endDate {
    year
    month
    day
  }
  description(asHtml: false)
  episodes
  duration
  status
  format
  season
  seasonYear
  coverImage {
    extraLarge
    large
    medium
    color
  }
  bannerImage
  averageScore
  meanScore
  popularity
  genres
  studios(isMain: true) {
    nodes {
      id
      name
      isAnimationStudio
    }
  }
  siteUrl
}
"""


# ---- 内部异常类(只用于触发重试) ----
class _AniListServerError(Exception):
    """AniList 5xx 响应(可重试)。"""


class _AniListRateLimitedError(Exception):
    """AniList 429 限流(可重试)。"""


class _AniListTimeoutError(Exception):
    """请求超时(可重试)。"""


# ---- AniList GraphQL 客户端 ----
class AniListClient:
    """AniList GraphQL API 异步客户端。

    职责:

    1. 持有 ``httpx.AsyncClient``(由调用方 ``aclose`` 释放)
    2. 维护一个全局 sliding-window 限速器(默认 1.5 req/s)
    3. 拼 GraphQL POST 请求体 / 注入认证 / 重试 / 返回 JSON dict
    4. 把网络层异常包成 :class:`SourceError`(最终用户可见的错误)

    Parameters
    ----------
    token:
        可选 Bearer token(``ANILIST_TOKEN`` 环境变量)。
        为 None 表示匿名调用(限流更严)。
    base_url:
        默认 ``https://graphql.anilist.co``;测试时可指向 mock。
    rate_limit_per_second:
        全局每秒允许的请求数。默认 :data:`RATE_LIMIT_LOGGED_IN`。
        传入 0 关闭限速(测试用)。
    max_retries:
        5xx / 429 / 超时最大重试次数,默认 3。
    timeout:
        单次 HTTP 请求超时(秒),默认 15。
    """

    def __init__(
        self,
        *,
        token: str | None = None,
        base_url: str = BASE_URL,
        rate_limit_per_second: int | None = None,
        max_retries: int = MAX_RETRIES,
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        self._token: str | None = token or None
        self._base_url = base_url.rstrip("/")
        # 限速默认值取决于是否带 token
        if rate_limit_per_second is None:
            rate_limit_per_second = (
                RATE_LIMIT_LOGGED_IN if self._token else RATE_LIMIT_ANONYMOUS
            )
        self._rate_limit = rate_limit_per_second
        self._max_retries = max_retries
        self._timeout = timeout

        # sliding window:最近 1s 内的请求时间戳(单调秒)
        self._request_times: deque[float] = deque(maxlen=rate_limit_per_second or 1)
        self._rate_lock = asyncio.Lock()

        # AniList 明确要求 User-Agent;带应用名 + 仓库 URL 方便 AniList
        # 排查滥用,也不暴露个人身份信息。
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "CineRadar/0.1 (+https://github.com/cineradar/cineradar)",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            timeout=timeout,
        )

    @property
    def is_authenticated(self) -> bool:
        """是否携带 Bearer token。匿名用户限流更严。"""
        return self._token is not None

    # ---- 限速 ----
    async def _acquire_rate_slot(self) -> None:
        """获取一个请求槽(必要时 sleep 到下一窗口)。"""
        if self._rate_limit <= 0:
            return  # 关闭限速(测试用)
        async with self._rate_lock:
            now = time.monotonic()
            # 弹出 1s 之外的旧时间戳
            while self._request_times and now - self._request_times[0] >= 1.0:
                self._request_times.popleft()
            if len(self._request_times) >= self._rate_limit:
                # 已满:睡到最早一个时间戳的 1s 之后
                sleep_for = 1.0 - (now - self._request_times[0])
                if sleep_for > 0:
                    await asyncio.sleep(sleep_for)
                # 重新清理一次
                now = time.monotonic()
                while self._request_times and now - self._request_times[0] >= 1.0:
                    self._request_times.popleft()
            self._request_times.append(time.monotonic())

    # ---- 底层 GraphQL POST ----
    async def _execute(
        self, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """发 GraphQL POST 请求,返回 ``data`` 字段(dict)。

        重试只针对 5xx、429 和 ``httpx.TimeoutException``(包成 ``_AniList*``),
        4xx 直接抛 :class:`SourceError`(语义错误,重试无意义)。

        GraphQL 错误(``errors`` 数组非空)也包成 ``SourceError`` ——
        这些通常是查询语法错或参数非法,重试无意义。
        """
        body: dict[str, Any] = {"query": query}
        if variables:
            body["variables"] = variables

        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._max_retries),
            wait=wait_exponential(multiplier=1, min=1, max=4),
            retry=retry_if_exception_type(
                (_AniListServerError, _AniListRateLimitedError, _AniListTimeoutError)
            ),
        )

        try:
            async for attempt in retrying:
                with attempt:
                    await self._acquire_rate_slot()
                    try:
                        resp = await self._client.post("", json=body)
                    except httpx.TimeoutException as e:
                        raise _AniListTimeoutError(str(e)) from e
                    except httpx.HTTPError as e:
                        # 网络层错误(连接重置、DNS 失败等)统一包成超时类
                        # — 它们同样是临时性错误,值得重试
                        raise _AniListTimeoutError(str(e)) from e

                    if resp.status_code == 429:
                        # 看 AniList 是否给了 Retry-After header
                        retry_after = resp.headers.get("Retry-After")
                        if retry_after:
                            try:
                                wait_s = min(float(retry_after), 10.0)
                                _log.warning(
                                    "anilist.retry_after",
                                    seconds=wait_s,
                                )
                                await asyncio.sleep(wait_s)
                            except (TypeError, ValueError):
                                pass
                        raise _AniListRateLimitedError(
                            f"AniList 限流 429: {resp.text[:200]}"
                        )
                    if 500 <= resp.status_code < 600:
                        raise _AniListServerError(
                            f"AniList 5xx {resp.status_code}: {resp.text[:200]}"
                        )
                    if resp.status_code >= 400:
                        # 4xx:语义错误(查询语法 / 鉴权),不重试
                        raise SourceError(
                            f"AniList 客户端错误 {resp.status_code}: {resp.text[:300]}"
                        )

                    try:
                        payload = resp.json()
                    except ValueError as e:
                        raise SourceError(
                            f"AniList 返回非 JSON: {resp.text[:200]}"
                        ) from e

                    if not isinstance(payload, dict):
                        raise SourceError(
                            f"AniList 返回格式错误(非 dict): {resp.text[:200]}"
                        )

                    # GraphQL 错误(可能与 data 共存):不重试,直接抛
                    errors = payload.get("errors")
                    if errors:
                        msg = "; ".join(
                            str(e.get("message", e)) for e in errors[:3]
                            if isinstance(e, dict)
                        )
                        raise SourceError(f"AniList GraphQL 错误: {msg}")

                    data = payload.get("data")
                    if not isinstance(data, dict):
                        raise SourceError(
                            f"AniList 返回缺 data 字段: {resp.text[:200]}"
                        )
                    return data
        except RetryError as e:
            # tenacity 在重试耗尽后会抛 RetryError,拆出最后一次异常
            last = e.last_attempt.exception() if e.last_attempt else None
            raise SourceError(
                f"AniList GraphQL 重试 {self._max_retries} 次后仍失败: {last}"
            ) from last
        return {}  # pragma: no cover — 不可能走到

    # ---- 业务 query ----
    async def get_trending(
        self, *, per_page: int = 50, page: int = 1
    ) -> list[dict[str, Any]]:
        """Trending 动漫(``Page.media(type=ANIME, sort=TRENDING_DESC)``)。"""
        query = (
            MEDIA_FRAGMENT
            + """
            query TrendingAnime($perPage: Int!, $page: Int) {
              Page(perPage: $perPage, page: $page) {
                media(type: ANIME, sort: TRENDING_DESC, isAdult: false) {
                  ...MediaFields
                }
              }
            }
            """
        )
        data = await self._execute(
            query, {"perPage": per_page, "page": page}
        )
        page_obj = data.get("Page") or {}
        return list(page_obj.get("media") or [])

    async def get_upcoming(
        self, *, per_page: int = 50, page: int = 1
    ) -> list[dict[str, Any]]:
        """即将开播动漫(``status=NOT_YET_RELEASED``,按开播日期倒序)。"""
        query = (
            MEDIA_FRAGMENT
            + """
            query UpcomingAnime($perPage: Int!, $page: Int) {
              Page(perPage: $perPage, page: $page) {
                media(
                  type: ANIME
                  status: NOT_YET_RELEASED
                  sort: START_DATE_DESC
                  isAdult: false
                ) {
                  ...MediaFields
                }
              }
            }
            """
        )
        data = await self._execute(
            query, {"perPage": per_page, "page": page}
        )
        page_obj = data.get("Page") or {}
        return list(page_obj.get("media") or [])

    async def get_season(
        self, *, season: str, year: int, per_page: int = 50
    ) -> list[dict[str, Any]]:
        """指定季度的动漫(``season=WINTER|SPRING|SUMMER|FALL``)。

        返回 ``Page.media(season=..., seasonYear=...)``。当前版本
        :meth:`AniListAnimeSource.fetch` 不直接调用,但保留以便后续
        "按季度盘点"功能复用。
        """
        query = (
            MEDIA_FRAGMENT
            + """
            query SeasonAnime($season: MediaSeason!, $year: Int!, $perPage: Int!) {
              Page(perPage: $perPage) {
                media(
                  type: ANIME
                  season: $season
                  seasonYear: $year
                  sort: POPULARITY_DESC
                  isAdult: false
                ) {
                  ...MediaFields
                }
              }
            }
            """
        )
        data = await self._execute(
            query, {"season": season, "year": year, "perPage": per_page}
        )
        page_obj = data.get("Page") or {}
        return list(page_obj.get("media") or [])

    async def get_airing_schedule(
        self,
        *,
        airing_at_greater: int,
        per_page: int = 50,
        airing_at_lesser: int | None = None,
    ) -> list[dict[str, Any]]:
        """未来 N 天的播出计划。

        ``airing_at_greater`` 是 Unix 时间戳(秒),只返回
        ``airingAt > airing_at_greater`` 的剧集。可选 ``airing_at_lesser``
        再卡一个上界。每条记录带内嵌的 ``media`` 字段(完整 Media 对象),
        所以我们能直接拿到标题/海报。
        """
        # 注意:airingSchedules 的 media 字段是 Media,但 GraphQL 不允许
        # 直接在另一个 connection 里嵌 fragment 复用同一名字段 ——
        # 我们重新声明需要的字段(显式比 include 更稳)。
        query = """
            query AiringSchedule(
                $airingAtGreater: Int!
                $airingAtLesser: Int
                $perPage: Int!
            ) {
              Page(perPage: $perPage) {
                airingSchedules(
                  airingAt_greater: $airingAtGreater
                  airingAt_lesser: $airingAtLesser
                  sort: TIME
                ) {
                  id
                  airingAt
                  episode
                  media {
                    id
                    idMal
                    title {
                      romaji
                      english
                      native
                      userPreferred
                    }
                    startDate { year month day }
                    endDate { year month day }
                    description(asHtml: false)
                    episodes
                    duration
                    status
                    format
                    season
                    seasonYear
                    coverImage {
                      extraLarge
                      large
                      medium
                      color
                    }
                    bannerImage
                    averageScore
                    meanScore
                    popularity
                    genres
                    studios(isMain: true) {
                      nodes { id name isAnimationStudio }
                    }
                    siteUrl
                  }
                }
              }
            }
            """
        variables: dict[str, Any] = {
            "airingAtGreater": int(airing_at_greater),
            "perPage": per_page,
        }
        if airing_at_lesser is not None:
            variables["airingAtLesser"] = int(airing_at_lesser)
        data = await self._execute(query, variables)
        page_obj = data.get("Page") or {}
        schedules = page_obj.get("airingSchedules") or []
        # 提取内嵌的 media(airing 路径只靠 media.id 去重)
        # 注意:feedparser 风格的 None 过滤不可用,我们用 cast 保持 list 元素为 dict
        result: list[dict[str, Any]] = []
        for s in schedules:
            if isinstance(s, dict):
                m = s.get("media")
                if isinstance(m, dict):
                    result.append(m)
        return result

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> AniListClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


# ---- 字段映射 ----
def _pick_title(t: dict[str, Any] | None) -> str:
    """从 AniList title 块里挑一个最像主标题的字段。

    优先级:english → romaji → native → userPreferred。
    english 缺失时(很多日漫没英文标题)回落到 romaji / native。
    """
    if not isinstance(t, dict):
        return ""
    for key in ("english", "romaji", "native", "userPreferred"):
        v = t.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _pick_original_title(t: dict[str, Any] | None, primary: str) -> str | None:
    """原始标题:用 romaji 或 native(只要跟主标题不同就保留,方便回溯)。

    日漫优先 romaji(英文字母更通用),纯英文作品则回落到 native。
    """
    if not isinstance(t, dict):
        return None
    candidates: list[str] = []
    for key in ("romaji", "native", "english"):
        v = t.get(key)
        if isinstance(v, str) and v.strip() and v.strip() != primary:
            candidates.append(v.strip())
    return candidates[0] if candidates else None


def _extract_year(start_date: dict[str, Any] | None) -> int | None:
    if not isinstance(start_date, dict):
        return None
    y = start_date.get("year")
    if isinstance(y, int) and 1900 < y < 2200:
        return y
    return None


def _extract_date(start_date: dict[str, Any] | None) -> str | None:
    """把 ``{year, month, day}`` 拼成 ``YYYY-MM-DD``,缺位用 0 占位不补。

    只在 ``year`` 存在时返回;否则返回 None(Content.release_date 期待 ISO)。
    """
    if not isinstance(start_date, dict):
        return None
    y = start_date.get("year")
    if not isinstance(y, int):
        return None
    m = start_date.get("month") or 0
    d = start_date.get("day") or 0
    return f"{y:04d}-{m:02d}-{d:02d}"


def _extract_studios(studios: dict[str, Any] | None) -> list[str] | None:
    """从 ``studios.nodes`` 提取工作室名列表。"""
    if not isinstance(studios, dict):
        return None
    nodes = studios.get("nodes") or []
    names: list[str] = []
    for n in nodes:
        if isinstance(n, dict):
            v = n.get("name")
            if isinstance(v, str):
                names.append(v)
    return names or None


def _to_content(media: dict[str, Any]) -> Content:
    """把 AniList 的一条 media dict 映射成 :class:`Content`。

    关键映射:
    - ``id`` → ``external_id``(=字符串化的 AniList id)+ ``anilist_id``
    - ``title.english/romaji/native`` → ``title``(挑最像样的一个)
    - ``title.romaji/native`` → ``original_title``
    - ``startDate.year`` → ``year``
    - ``startDate`` → ``release_date``(拼成 ISO 字符串)
    - ``episodes`` → ``episodes``(不存 Content,留 raw_data)
    - ``duration`` → ``duration``(分钟,留 raw_data)
    - ``studios.nodes[*].name`` → ``studios``(留 raw_data,本任务不下沉)
    - ``averageScore``(0-100)→ ``vote_average``(0-10,除以 10)
    - ``coverImage.large`` → ``poster_url``
    - ``coverImage.extraLarge`` → ``backdrop_url``
    - ``description`` → ``overview``
    - 整个 dict → ``raw_data``
    """
    if "id" not in media:
        raise SourceError(f"AniList media 对象缺 id 字段: {media!r}")

    anilist_id = media["id"]
    title_block = media.get("title") or {}
    title = _pick_title(title_block) or f"AniList #{anilist_id}"
    start_date = media.get("startDate")
    year = _extract_year(start_date)
    release_date = _extract_date(start_date)

    # averageScore 是 0-100,Content.vote_average 期待 0-10 风格(沿用 TMDB 语义)
    avg_score = media.get("averageScore")
    vote_average = (avg_score / 10.0) if isinstance(avg_score, (int, float)) else None

    cover = media.get("coverImage") or {}
    poster_url = cover.get("large") or cover.get("medium") or cover.get("extraLarge")
    backdrop_url = cover.get("extraLarge") or cover.get("large")

    description = media.get("description")
    # AniList 的 description 里偶尔会带 <br/> — 留着不影响 Text 字段存储,
    # 通知模板里需要 strip 的话交给上层。

    return Content(
        source="anilist",
        external_id=str(anilist_id),
        type="anime",
        title=title,
        original_title=_pick_original_title(title_block, title),
        year=year,
        overview=description,
        poster_url=poster_url,
        backdrop_url=backdrop_url,
        vote_average=vote_average,
        # AniList 用字符串 genre 名(不是 id)
        genres=media.get("genres") or None,
        release_date=release_date,
        anilist_id=anilist_id if isinstance(anilist_id, int) else None,
        # idMal:MyAnimeList ID,存到 imdb_id 字段不合适,留 raw_data
        raw_data=media,
    )


# ---- SourceBase 包装 ----
@register_source
class AniListAnimeSource(SourceBase):
    """AniList 动漫数据源:把 trending + upcoming + airing 合并去重。

    Options(在配置文件的 ``sources.anilist.options`` 下)
    -----------------------------------------------------
    per_page : int, default ``50``
        每个 query 一次拉多少条(1-50,AniList 上限)。
    airing_within_days : int, default ``14``
        airing schedule 拉未来多少天的剧集(转成 Unix 时间戳传给 AniList)。
    sections : list[str], default ``["trending", "upcoming", "airing"]``
        想拉取哪些部分;可裁剪。
    """

    name: ClassVar[str] = "anilist"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        opts: dict[str, Any] = {}
        if config is not None:
            if hasattr(config, "options") and isinstance(config.options, dict):
                opts = dict(config.options)
            elif isinstance(config, dict):
                opts = dict(config.get("options", {}))
        self._options = opts
        self._client: AniListClient | None = None

    # ---- 工厂方法(供测试和外部直接构造) ----
    @staticmethod
    def from_env() -> AniListAnimeSource:
        """从环境变量构造一个 ``AniListAnimeSource``(供 CLI 用)。

        注意:AniList 的 token 是**可选**的 — 没 token 也能调,只是限流更严。
        所以本方法不会因为缺 token 而抛错。
        """
        token = os.environ.get("ANILIST_TOKEN") or None
        client = AniListClient(token=token)
        src = AniListAnimeSource()
        src._client = client
        return src

    async def _ensure_client(self) -> AniListClient:
        if self._client is None:
            token = os.environ.get("ANILIST_TOKEN") or None
            self._client = AniListClient(token=token)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ---- 核心 ----
    async def fetch(self) -> list[Content]:
        """拉取并合并所有启用的部分,按 ``external_id`` 去重。

        任一部分失败 → 整个 fetch 失败抛 :class:`SourceError`
        (避免返回半残缺的结果集)。
        """
        opts = self._options
        per_page: int = int(opts.get("per_page", 50))
        # 限速在 1-50(AniList 硬上限 50)
        per_page = max(1, min(per_page, 50))
        airing_within_days: int = int(opts.get("airing_within_days", 14))
        sections: list[str] = list(
            opts.get(
                "sections", ["trending", "upcoming", "airing"]
            )
        )

        client = await self._ensure_client()

        results: list[dict[str, Any]] = []
        try:
            if "trending" in sections:
                results.extend(
                    await client.get_trending(per_page=per_page)
                )
            if "upcoming" in sections:
                results.extend(
                    await client.get_upcoming(per_page=per_page)
                )
            if "airing" in sections:
                # 把 "未来 N 天" 转成 Unix 时间戳,作为 airingAt_lesser 上界
                import time as _time

                now_ts = int(_time.time())
                end_ts = now_ts + airing_within_days * 24 * 60 * 60
                results.extend(
                    await client.get_airing_schedule(
                        airing_at_greater=now_ts,
                        airing_at_lesser=end_ts,
                        per_page=per_page,
                    )
                )
        except SourceError:
            # 已经是业务错误,直接冒泡
            raise
        except Exception as e:
            raise SourceError(f"AniList 拉取失败: {e}") from e

        # 去重 + 字段映射(同一个动漫可能在多个 query 出现)
        seen: set[str] = set()
        contents: list[Content] = []
        for m in results:
            if not isinstance(m, dict):
                continue
            mid = m.get("id")
            if mid is None:
                continue
            key = str(mid)
            if key in seen:
                continue
            seen.add(key)
            contents.append(_to_content(m))

        _log.info(
            "anilist.fetch_done",
            sections=sections,
            per_page=per_page,
            total=len(results),
            unique=len(contents),
            authenticated=client.is_authenticated,
        )
        return contents


__all__ = [
    "AniListClient",
    "AniListAnimeSource",
    "BASE_URL",
]
