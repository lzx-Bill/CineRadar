"""CineRadar TMDB(themoviedb.org)电影数据源适配器。

提供两个公开的类:

- :class:`TMDBClient`  — 底层异步 HTTP 客户端(``httpx.AsyncClient``),
  负责认证、限速、重试,以及 4 个常用端点的 raw 调用。
- :class:`TMDBMovieSource` — 继承 :class:`SourceBase`,在 :meth:`fetch` 中
  合并 ``upcoming`` + ``now_playing`` + ``popular`` + ``trending`` 的结果,
  转换为 :class:`Content` 列表返回,失败时抛 :class:`SourceError`。

认证
----
TMDB 同时支持 v3 API key(query param ``api_key``)和 v4 Bearer token
(``Authorization: Bearer <token>``)。本适配器**优先**使用 v4 Bearer token
(若 ``TMDB_BEARER_TOKEN`` 已设置),否则回落到 v3 ``TMDB_API_KEY``。
两个值都从环境变量读取,不支持命令行参数(避免泄漏到 shell history)。

限速
----
TMDB 官方限制 50 req/s,但实际经验建议 4 req/s 留足余量。本模块用一个
:func:`asyncio.Semaphore` + 最近时间戳列表实现一个简单 token bucket,
全局每秒最多 4 次。

重试
----
对 5xx 响应和超时,用 :mod:`tenacity` 做最多 3 次、指数退避(1s/2s/4s)的
自动重试;4xx 直接抛出 ``SourceError``(语义错误,重试无意义)。
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from typing import Any, ClassVar, Literal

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

_log = get_logger("cineradar.sources.tmdb")


# ---- 常量 ----
BASE_URL: str = "https://api.themoviedb.org/3"
IMAGE_BASE_URL: str = "https://image.tmdb.org/t/p/w500"
TIMEOUT_SECONDS: float = 15.0

# 限速:全局 4 req/s(留 12.5x 余量,防 burst 把 50 req/s 配额打爆)
RATE_LIMIT_PER_SECOND: int = 4

# 重试:3 次,1s/2s/4s 指数退避
MAX_RETRIES: int = 3

# API key 缺失时的统一错误消息(用户能直接复制粘贴去申请)
_MISSING_KEY_MSG = (
    "请设置 TMDB_API_KEY 环境变量或 v4 token。申请地址:"
    "https://www.themoviedb.org/settings/api"
)


# ---- 内部异常类(只用于触发重试/区分错误类型) ----
class _TMDBServerError(Exception):
    """TMDB 5xx 响应(可重试)。"""


class _TMDBTimeoutError(Exception):
    """请求超时(可重试)。"""


# ---- TMDB 客户端 ----
class TMDBClient:
    """TMDB API 异步客户端。

    职责:

    1. 持有 ``httpx.AsyncClient``(由调用方 ``aclose`` 释放)
    2. 维护一个全局 token bucket 限速器
    3. 拼 URL / 注入认证 / 重试 / 返回 JSON dict
    4. 把网络层异常包成 :class:`SourceError`(最终用户可见的错误)

    Parameters
    ----------
    api_key:
        v3 API key。若同时给了 ``bearer_token``,Bearer 优先。
    bearer_token:
        v4 read access token(``eyJ...`` 开头)。
    base_url:
        默认 ``https://api.themoviedb.org/3``;测试时可指向 mock。
    rate_limit_per_second:
        全局每秒允许的请求数,默认 4。
    max_retries:
        5xx / 超时最大重试次数,默认 3。
    timeout:
        单次 HTTP 请求超时(秒),默认 15。
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        bearer_token: str | None = None,
        base_url: str = BASE_URL,
        rate_limit_per_second: int = RATE_LIMIT_PER_SECOND,
        max_retries: int = MAX_RETRIES,
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        if not api_key and not bearer_token:
            raise SourceError(f"TMDB 客户端未配置任何凭据。{_MISSING_KEY_MSG}")

        # Bearer 优先(v4 token 的权限和稳定性都更好)
        self._bearer_token: str | None = bearer_token or None
        self._api_key: str | None = api_key or None
        self._base_url = base_url.rstrip("/")
        self._rate_limit = rate_limit_per_second
        self._max_retries = max_retries
        self._timeout = timeout

        # token bucket:最近 1s 内的请求时间戳(单调秒)
        self._request_times: deque[float] = deque(maxlen=rate_limit_per_second)
        self._rate_lock = asyncio.Lock()

        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "CineRadar/0.1 (+https://github.com/cineradar/cineradar)",
        }
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"

        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            timeout=timeout,
        )

    # ---- 限速 ----
    async def _acquire_rate_slot(self) -> None:
        """获取一个请求槽(必要时 sleep 到下一窗口)。"""
        if self._rate_limit <= 0:
            return  # 关闭限速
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

    # ---- 底层 HTTP ----
    async def _request_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """发 GET 请求,返回解析后的 JSON。

        重试只针对 5xx 和 ``httpx.TimeoutException``(包成 :class:`_TMDBTimeout`),
        4xx 直接抛 :class:`SourceError`(语义错误,重试无意义)。
        """
        # Bearer 模式下不传 api_key query param,反之必传
        q: dict[str, Any] = dict(params or {})
        if not self._bearer_token and self._api_key:
            q.setdefault("api_key", self._api_key)

        # reraise=False(default):耗尽时 tenacity 抛 ``RetryError``,
        # 我们在外面统一包成 :class:`SourceError` 给调用方。
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._max_retries),
            wait=wait_exponential(multiplier=1, min=1, max=4),
            retry=retry_if_exception_type((_TMDBServerError, _TMDBTimeoutError)),
        )

        try:
            async for attempt in retrying:
                with attempt:
                    await self._acquire_rate_slot()
                    try:
                        resp = await self._client.get(path, params=q)
                    except httpx.TimeoutException as e:
                        raise _TMDBTimeoutError(str(e)) from e
                    except httpx.HTTPError as e:
                        # 网络层错误(连接重置、DNS 失败等)统一包成超时类
                        # — 它们同样是临时性错误,值得重试
                        raise _TMDBTimeoutError(str(e)) from e

                    if 500 <= resp.status_code < 600:
                        raise _TMDBServerError(
                            f"TMDB {path} 返回 {resp.status_code}: {resp.text[:200]}"
                        )
                    if resp.status_code >= 400:
                        # 4xx:语义错误,无重试价值(也不在 retry 类型里)
                        raise SourceError(
                            f"TMDB {path} 客户端错误 {resp.status_code}: {resp.text[:300]}"
                        )

                    try:
                        return resp.json()
                    except ValueError as e:
                        raise SourceError(
                            f"TMDB {path} 返回非 JSON: {resp.text[:200]}"
                        ) from e
        except RetryError as e:
            # tenacity 在重试耗尽后会抛 RetryError,拆出最后一次异常
            last = e.last_attempt.exception() if e.last_attempt else None
            raise SourceError(
                f"TMDB {path} 重试 {self._max_retries} 次后仍失败: {last}"
            ) from last
        # tenacity 成功路径会从 async for 正常返回,这里兜个 return
        return None  # pragma: no cover — 不可能走到

    # ---- 业务端点 ----
    async def get_upcoming(
        self,
        *,
        region: str | None = None,
        language: str = "zh-CN",
    ) -> list[dict[str, Any]]:
        """即将上映。``region`` 用 ISO 3166-1(``CN`` / ``US`` / ``JP`` ...)。"""
        params: dict[str, Any] = {"language": language}
        if region:
            params["region"] = region
        data = await self._request_json("/movie/upcoming", params)
        return list(data.get("results", [])) if isinstance(data, dict) else []

    async def get_now_playing(
        self,
        *,
        region: str | None = None,
        language: str = "zh-CN",
    ) -> list[dict[str, Any]]:
        """正在热映。"""
        params: dict[str, Any] = {"language": language}
        if region:
            params["region"] = region
        data = await self._request_json("/movie/now_playing", params)
        return list(data.get("results", [])) if isinstance(data, dict) else []

    async def get_popular(self, *, language: str = "zh-CN") -> list[dict[str, Any]]:
        """当前热门(无 region 参数,TMDB 端点定义如此)。"""
        params = {"language": language}
        data = await self._request_json("/movie/popular", params)
        return list(data.get("results", [])) if isinstance(data, dict) else []

    async def get_trending(
        self,
        *,
        time_window: Literal["day", "week"] = "week",
        media_type: Literal["movie", "tv", "person", "all"] = "movie",
        language: str = "zh-CN",
    ) -> list[dict[str, Any]]:
        """Trending(``/trending/{media_type}/{time_window}``)。"""
        path = f"/trending/{media_type}/{time_window}"
        data = await self._request_json(path, {"language": language})
        return list(data.get("results", [])) if isinstance(data, dict) else []

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> TMDBClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


# ---- 字段映射 ----
def _poster_url(path: str | None) -> str | None:
    if not path:
        return None
    # TMDB 返回的 path 已经带前导 "/"
    return f"{IMAGE_BASE_URL}{path}" if path.startswith("/") else f"{IMAGE_BASE_URL}/{path}"


def _extract_year(release_date: str | None) -> int | None:
    if not release_date or len(release_date) < 4:
        return None
    try:
        return int(release_date[:4])
    except ValueError:
        return None


def _to_content(movie: dict[str, Any]) -> Content:
    """把 TMDB 的一条 movie dict 映射成 :class:`Content`。

    - ``id`` → ``external_id``(=字符串化的 TMDB id)+ ``tmdb_id``
    - ``title`` → ``title``
    - ``original_title`` → ``original_title``
    - ``release_date`` → ``release_date`` + 提取年份到 ``year``
    - ``overview`` → ``overview``
    - ``poster_path`` / ``backdrop_path`` → 完整 URL
    - ``vote_average`` → ``vote_average``
    - ``genre_ids`` → ``genres``(暂时存 ID 列表,后续可换成映射)
    - 原始 JSON → ``raw_data``(便于跨源去重 / 字段回溯)
    """
    if "id" not in movie:
        raise SourceError(f"TMDB 电影对象缺 id 字段: {movie!r}")

    tmdb_id = movie["id"]
    release_date = movie.get("release_date")
    return Content(
        source="tmdb",
        external_id=str(tmdb_id),
        type="movie",
        title=movie.get("title") or movie.get("original_title") or "",
        original_title=movie.get("original_title"),
        year=_extract_year(release_date),
        overview=movie.get("overview"),
        poster_url=_poster_url(movie.get("poster_path")),
        backdrop_url=_poster_url(movie.get("backdrop_path")),
        vote_average=movie.get("vote_average"),
        genres=movie.get("genre_ids") or None,
        release_date=release_date,
        tmdb_id=tmdb_id if isinstance(tmdb_id, int) else None,
        raw_data=movie,
    )


# ---- SourceBase 包装 ----
@register_source
class TMDBMovieSource(SourceBase):
    """TMDB 电影数据源:把 4 个端点合并去重后返回 :class:`Content` 列表。

    Options(在配置文件的 ``sources.tmdb.options`` 下)
    --------------------------------------------------
    region : str, optional
        ISO 3166-1 国家码(``CN`` / ``US`` / ``JP`` ...),影响 upcoming / now_playing。
    language : str, default ``"zh-CN"``
        TMDB 返回字段的语言。
    include_adult : bool, default ``False``
        TMDB 是否包含成人内容(透传给 API,本适配器不主动过滤)。
    sections : list[str], optional
        想拉取哪些端点,默认 ``["upcoming", "now_playing", "popular", "trending"]``。
    trending_window : str, default ``"week"``
        ``"day"`` / ``"week"``。
    """

    name: ClassVar[str] = "tmdb"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        # 从 config.options 读(若传了),否则留 None 让 CLI 决定
        opts: dict[str, Any] = {}
        if config is not None:
            if hasattr(config, "options") and isinstance(config.options, dict):
                opts = dict(config.options)
            elif isinstance(config, dict):
                opts = dict(config.get("options", {}))
        self._options = opts
        self._client: TMDBClient | None = None

    # ---- 工厂方法(供测试和外部直接构造) ----
    @staticmethod
    def from_env(
        *,
        region: str | None = None,
        language: str = "zh-CN",
    ) -> TMDBMovieSource:
        """从环境变量构造一个 ``TMDBMovieSource``(供 CLI 用)。"""
        bearer = os.environ.get("TMDB_BEARER_TOKEN")
        api_key = os.environ.get("TMDB_API_KEY")
        if not bearer and not api_key:
            raise SourceError(
                f"未检测到 TMDB 凭据。{_MISSING_KEY_MSG}"
            )
        client = TMDBClient(bearer_token=bearer, api_key=api_key)
        src = TMDBMovieSource(config={"options": {"region": region, "language": language}})
        src._client = client
        return src

    async def _ensure_client(self) -> TMDBClient:
        if self._client is None:
            bearer = os.environ.get("TMDB_BEARER_TOKEN")
            api_key = os.environ.get("TMDB_API_KEY")
            if not bearer and not api_key:
                raise SourceError(
                    f"未检测到 TMDB 凭据。{_MISSING_KEY_MSG}"
                )
            self._client = TMDBClient(bearer_token=bearer, api_key=api_key)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ---- 核心 ----
    async def fetch(self) -> list[Content]:
        """拉取并合并所有启用的端点,按 ``external_id`` 去重。

        任意一个端点失败,整个 fetch 失败抛 :class:`SourceError`
        (避免返回半残缺的结果集)。
        """
        opts = self._options
        region = opts.get("region")
        language = opts.get("language", "zh-CN")
        sections: list[str] = list(
            opts.get("sections", ["upcoming", "now_playing", "popular", "trending"])
        )
        trending_window = opts.get("trending_window", "week")

        client = await self._ensure_client()

        results: list[dict[str, Any]] = []
        try:
            if "upcoming" in sections:
                results.extend(
                    await client.get_upcoming(region=region, language=language)
                )
            if "now_playing" in sections:
                results.extend(
                    await client.get_now_playing(region=region, language=language)
                )
            if "popular" in sections:
                results.extend(await client.get_popular(language=language))
            if "trending" in sections:
                # trending_window 来自 opts.get("trending_window", "week"),类型是 Any
                # 但 Any 兼容 Literal["day","week"],mypy 不会再报警
                results.extend(
                    await client.get_trending(
                        time_window=trending_window,
                        media_type="movie",
                        language=language,
                    )
                )
        except SourceError:
            # 已经是业务错误,直接冒泡
            raise
        except Exception as e:
            raise SourceError(f"TMDB 拉取失败: {e}") from e

        # 去重(同一个电影可能在多个端点出现)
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
            "tmdb.fetch_done",
            sections=sections,
            region=region,
            language=language,
            total=len(results),
            unique=len(contents),
        )
        return contents


__all__ = [
    "TMDBClient",
    "TMDBMovieSource",
    "BASE_URL",
    "IMAGE_BASE_URL",
]
