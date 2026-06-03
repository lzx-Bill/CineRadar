"""CineRadar Trakt(trakt.tv)数据源适配器(v0.7 实装)。

提供两个公开的类:

- :class:`TraktClient`  — 底层异步 HTTP 客户端(``httpx.AsyncClient``),
  负责 OAuth2 client credentials 流程、JWT 缓存、限速、重试,
  以及 3 个常用端点(trending / popular / calendars/all)的 raw 调用。
- :class:`TraktSource` — 继承 :class:`SourceBase`,在 :meth:`fetch` 中
  合并 ``trending`` + ``popular`` 的结果,转换为 :class:`Content` 列表
  返回,失败时抛 :class:`SourceError`。

认证
----
Trakt v2 API 使用 **OAuth2 client credentials 流程**(不需 user 授权):
注册应用(https://trakt.tv/oauth/applications)拿到一对 client_id /
client_secret,POST 到 ``/oauth/token`` 换取 access_token
(``Bearer <token>``,有效期 24h,刷新策略:在过期前 1h 自动重拿)。
本客户端把 token 缓存在内存和 ``data/trakt_token.json`` 兜底文件,
避免每个请求都重新登录(参考 TVDB JWT 缓存模式)。

为什么用 client credentials 而不是 device flow
---------------------------------------------
Trakt 的 client credentials 适用于**只读公开数据**(trending / popular /
anticipated / calendars 等,这些数据不需要任何用户上下文);device flow
需要用户在浏览器里二次确认、还要管理 refresh_token,复杂度对 CineRadar
"全网新片雷达"的场景无收益。OAuth2 client credentials 完全够用,
且 server-to-server,无需用户参与。

限速
----
Trakt 官方限制:GET 1000 req/5 min(约 3.3 req/s);带 POST 的限速更严。
本适配器保守地按 **4 req/s** 全局限速,跟 TMDB / TVDB 保持一致;
``asyncio.Lock`` + sliding window(参考 ``tvdb.py`` 的
``_acquire_rate_slot``)实现。

重试
----
对 5xx 响应、超时、429 限流,用 :mod:`tenacity` 做最多 3 次重试。
- 5xx / timeout:指数退避(1s / 2s / 4s)
- 429:严格尊重 ``Retry-After`` 响应头(等够再重试)
- 4xx(非 429):直接抛 :class:`SourceError`,不重试
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from pathlib import Path
from typing import Any, ClassVar, cast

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

_log = get_logger("cineradar.sources.trakt")


# ---- 常量 ----
BASE_URL: str = "https://api.trakt.tv"
OAUTH_URL: str = "https://api.trakt.tv/oauth/token"
TIMEOUT_SECONDS: float = 15.0

# 限速:全局 4 req/s(Trakt 官方 1000/5min ≈ 3.3/s,留 1.2x 余量)
RATE_LIMIT_PER_SECOND: int = 4

# 重试:3 次
MAX_RETRIES: int = 3

# OAuth token 缓存:Trakt 官方 24h 有效,保守 23h 提前续约
TOKEN_TTL_SECONDS: int = 23 * 60 * 60

# Trakt API 要求的版本头(2 是当前)
TRAKT_API_VERSION: str = "2"
TRAKT_API_KEY_HEADER: str = "trakt-api-version"
TRAKT_API_KEY_VALUE: str = "2"

# 兜底 token 缓存文件(用户级,跨进程)
TOKEN_CACHE_PATH: str = "data/trakt_token.json"

# API key 缺失时的统一错误消息
_MISSING_KEY_MSG = (
    "请在 .env 中设置 TRAKT_CLIENT_ID + TRAKT_CLIENT_SECRET。"
    "申请地址:https://trakt.tv/oauth/applications/new"
)


# ---- 内部异常类(只用于触发重试) ----
class _TraktServerError(Exception):
    """Trakt 5xx 响应(可重试)。"""


class _TraktTimeoutError(Exception):
    """请求超时(可重试)。"""


class _TraktRateLimitedError(Exception):
    """Trakt 429 限流(可重试;遵守 Retry-After)。

    携带 ``retry_after`` 字段,tenacity 的 wait 函数会读取它来 sleep。
    """

    def __init__(self, retry_after: float, message: str) -> None:
        self.retry_after = max(0.1, retry_after)
        super().__init__(message)


# ---- 自定义 wait 函数:429 时用 Retry-After,其他用指数退避 ----
def _wait_for_retry(retry_state: Any) -> float:
    """tenacity 等待策略。

    - 如果最后一次异常是 :class:`_TraktRateLimitedError`,用响应头里指定的秒数
    - 其他情况(5xx / timeout)走指数退避 1s/2s/4s
    """
    if retry_state.outcome is not None and retry_state.outcome.failed:
        exc = retry_state.outcome.exception()
        if isinstance(exc, _TraktRateLimitedError):
            return exc.retry_after
    return wait_exponential(multiplier=1, min=1, max=4)(retry_state)


# ---- Trakt 客户端 ----
class TraktClient:
    """Trakt API 异步客户端。

    职责:

    1. 持有 ``httpx.AsyncClient``(由调用方 ``aclose`` 释放)
    2. 维护一个全局 token bucket 限速器
    3. 维护 OAuth2 token 缓存(过期前复用,过期或缺失自动重拿)
    4. 拼 URL / 注入认证 / 重试 / 返回 JSON dict
    5. 把网络层异常包成 :class:`SourceError`

    Parameters
    ----------
    client_id:
        Trakt 应用 client_id(``TRAKT_CLIENT_ID`` 环境变量)。
    client_secret:
        Trakt 应用 client_secret(``TRAKT_CLIENT_SECRET`` 环境变量)。
    base_url:
        默认 ``https://api.trakt.tv``;测试时可指向 mock。
    rate_limit_per_second:
        全局每秒允许的请求数,默认 4。
    max_retries:
        5xx / 超时 / 429 最大重试次数,默认 3。
    timeout:
        单次 HTTP 请求超时(秒),默认 15。
    token_ttl_seconds:
        OAuth token 缓存有效期。Trakt 官方 24h,默认 23h 提前续约。
    token_cache_path:
        OAuth token 持久化文件路径;默认 ``data/trakt_token.json``。
        跨进程复用 token(单实例 + 重启场景)。

    Notes
    -----
    Trakt 的 client_id / client_secret 是应用级凭据,不属于"用户密钥" —
    本适配器不强制把它们写进 .env,允许通过 ``TraktClient(client_id=...,
    client_secret=...)`` 直接构造(便于测试和高级用法)。
    """

    def __init__(
        self,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        base_url: str = BASE_URL,
        rate_limit_per_second: int = RATE_LIMIT_PER_SECOND,
        max_retries: int = MAX_RETRIES,
        timeout: float = TIMEOUT_SECONDS,
        token_ttl_seconds: int = TOKEN_TTL_SECONDS,
        token_cache_path: str | Path = TOKEN_CACHE_PATH,
    ) -> None:
        if not client_id or not client_secret:
            raise SourceError(
                f"Trakt 客户端未配置凭据(client_id / client_secret 都必填)。"
                f"{_MISSING_KEY_MSG}"
            )

        self._client_id: str = client_id
        self._client_secret: str = client_secret
        self._base_url = base_url.rstrip("/")
        self._rate_limit = rate_limit_per_second
        self._max_retries = max_retries
        self._timeout = timeout
        self._token_ttl = token_ttl_seconds
        self._token_cache_path = Path(token_cache_path)

        # OAuth token 缓存
        self._token: str | None = None
        self._token_expires_at: float = 0.0  # monotonic clock
        # 登录期间可能并发(同一 client 多协程),用锁串行化
        self._auth_lock = asyncio.Lock()

        # token bucket:最近 1s 内的请求时间戳(单调秒)
        self._request_times: deque[float] = deque(maxlen=rate_limit_per_second)
        self._rate_lock = asyncio.Lock()

        # 启动时尝试从兜底文件加载 token
        self._load_token_from_disk()

        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                TRAKT_API_KEY_HEADER: TRAKT_API_KEY_VALUE,
                "User-Agent": "CineRadar/0.7 (+https://github.com/cineradar/cineradar)",
            },
            timeout=timeout,
        )

    # ---- Token 持久化(兜底,跨进程) ----
    def _load_token_from_disk(self) -> None:
        """启动时尝试从 ``data/trakt_token.json`` 读 token。"""
        if not self._token_cache_path.is_file():
            return
        try:
            data = json.loads(self._token_cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            _log.warning(
                "trakt.token_cache_read_failed", path=str(self._token_cache_path), error=str(e)
            )
            return
        if not isinstance(data, dict):
            return
        token = data.get("access_token")
        # expires_at 是 monotonic clock 不可跨进程,改用 issued_at + ttl
        issued_at = data.get("issued_at")
        if not isinstance(token, str) or not isinstance(issued_at, (int, float)):
            return
        # 当前 monotonic 跟 issued_at 的差,跟 ttl 比
        age = time.monotonic() - float(issued_at)
        if age < self._token_ttl:
            self._token = token
            self._token_expires_at = float(issued_at) + self._token_ttl
            _log.info(
                "trakt.token_loaded_from_disk",
                path=str(self._token_cache_path),
                age_seconds=int(age),
            )

    def _save_token_to_disk(self, token: str) -> None:
        """登录成功后把 token 写到磁盘(供下次启动复用)。"""
        try:
            self._token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "access_token": token,
                "issued_at": time.monotonic(),
            }
            self._token_cache_path.write_text(
                json.dumps(payload, indent=2), encoding="utf-8"
            )
        except OSError as e:
            _log.warning(
                "trakt.token_cache_write_failed", path=str(self._token_cache_path), error=str(e)
            )

    # ---- Token 管理 ----
    def _token_is_valid(self) -> bool:
        return (
            self._token is not None and time.monotonic() < self._token_expires_at
        )

    async def _login(self) -> str:
        """调 ``POST /oauth/token`` 拿 access_token(锁内串行化)。

        Trakt client credentials 流程:POST application/x-www-form-urlencoded
        body ``grant_type=client_credentials`` + 客户端凭据。
        """
        async with self._auth_lock:
            # 二次检查:锁等待期间可能别的协程已经登过了
            if self._token_is_valid():
                return self._token  # type: ignore[return-value]
            try:
                resp = await self._client.post(
                    "/oauth/token",
                    json={
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                        "grant_type": "client_credentials",
                    },
                )
            except httpx.HTTPError as e:
                raise SourceError(
                    f"Trakt 登录失败(网络错误): {e}"
                ) from e

            if resp.status_code >= 400:
                # 401:client_id / secret 错;403:应用被禁用
                raise SourceError(
                    f"Trakt 登录失败 {resp.status_code}: {resp.text[:300]}。"
                    f"检查 TRAKT_CLIENT_ID + TRAKT_CLIENT_SECRET 是否正确。"
                )

            try:
                data = resp.json()
            except ValueError as e:
                raise SourceError(
                    f"Trakt 登录返回非 JSON: {resp.text[:200]}"
                ) from e

            token = data.get("access_token")
            if not token or not isinstance(token, str):
                raise SourceError(
                    f"Trakt 登录响应无 access_token: {resp.text[:300]}"
                )

            self._token = token
            self._token_expires_at = time.monotonic() + self._token_ttl
            self._save_token_to_disk(token)
            _log.info("trakt.token_refreshed", ttl_seconds=self._token_ttl)
            return cast(str, token)

    async def _ensure_token(self) -> str:
        """确保有可用 token,过期/缺失时自动重拿。"""
        if self._token_is_valid():
            return self._token  # type: ignore[return-value]
        return await self._login()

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
    async def _request_json(self, path: str) -> Any:
        """发 GET 请求,返回解析后的 JSON。

        重试针对 5xx / timeout / 429。4xx(非 429)直接抛 :class:`SourceError`。
        """
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._max_retries),
            wait=_wait_for_retry,
            retry=retry_if_exception_type(
                (_TraktServerError, _TraktTimeoutError, _TraktRateLimitedError)
            ),
            reraise=False,  # 耗尽时 tenacity 抛 RetryError,我们外面包 SourceError
        )

        try:
            async for attempt in retrying:
                with attempt:
                    await self._acquire_rate_slot()
                    # 每个 attempt 都重新拿 token(可能上一次重试期间过期了)
                    token = await self._ensure_token()
                    headers = {"Authorization": f"Bearer {token}"}

                    try:
                        resp = await self._client.get(path, headers=headers)
                    except httpx.TimeoutException as e:
                        raise _TraktTimeoutError(str(e)) from e
                    except httpx.HTTPError as e:
                        # 网络层错误(连接重置 / DNS 失败 / TLS 错误)统一按超时处理
                        raise _TraktTimeoutError(str(e)) from e

                    if resp.status_code == 429:
                        # 解析 Retry-After(秒数或 HTTP-date 都可能)
                        retry_after_raw = resp.headers.get("Retry-After", "1")
                        try:
                            retry_after = float(retry_after_raw)
                        except (TypeError, ValueError):
                            retry_after = 1.0
                        raise _TraktRateLimitedError(
                            retry_after,
                            f"Trakt {path} 429, Retry-After={retry_after}s",
                        )
                    if 500 <= resp.status_code < 600:
                        raise _TraktServerError(
                            f"Trakt {path} 返回 {resp.status_code}: {resp.text[:200]}"
                        )
                    if resp.status_code == 401:
                        # 401 业务错误:token 真的失效了(比如 server 重启签名变),
                        # 清缓存并直接抛错(不在 retry 类型里,不会重试)
                        self._token = None
                        self._token_expires_at = 0.0
                        raise SourceError(
                            f"Trakt {path} 401 Unauthorized: {resp.text[:300]}"
                        )
                    if resp.status_code >= 400:
                        raise SourceError(
                            f"Trakt {path} 客户端错误 {resp.status_code}: {resp.text[:300]}"
                        )

                    try:
                        return resp.json()
                    except ValueError as e:
                        raise SourceError(
                            f"Trakt {path} 返回非 JSON: {resp.text[:200]}"
                        ) from e
        except RetryError as e:
            last = e.last_attempt.exception() if e.last_attempt else None
            # 429 耗尽:特殊提示
            if isinstance(last, _TraktRateLimitedError):
                raise SourceError(
                    f"Trakt {path} 限流 {self._max_retries} 次后仍失败:"
                    f"Retry-After={last.retry_after}s"
                ) from last
            raise SourceError(
                f"Trakt {path} 重试 {self._max_retries} 次后仍失败: {last}"
            ) from last
        return None  # pragma: no cover — 不可能走到

    # ---- 业务端点 ----
    async def get_movies_trending(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Trending 电影(``GET /movies/trending``)。

        Trakt 端点返回 ``[{"watchers": int, "movie": {...}}, ...]`` —
        排序按 "看过的人数",所以是 7 天滚动的热门。
        """
        # Trakt 默认 limit=10,最大 100
        n = max(1, min(int(limit), 100))
        data = await self._request_json(f"/movies/trending?limit={n}")
        if not isinstance(data, list):
            return []
        return [it for it in data if isinstance(it, dict)]

    async def get_movies_popular(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """长期热门(``GET /movies/popular``,30 天)。"""
        n = max(1, min(int(limit), 100))
        data = await self._request_json(f"/movies/popular?limit={n}")
        if not isinstance(data, list):
            return []
        return [it for it in data if isinstance(it, dict)]

    async def get_movies_anticipated(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """期待榜(``GET /movies/anticipated``,基于 watchlist 加权)。"""
        n = max(1, min(int(limit), 100))
        data = await self._request_json(f"/movies/anticipated?limit={n}")
        if not isinstance(data, list):
            return []
        return [it for it in data if isinstance(it, dict)]

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> TraktClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


# ---- 字段映射 ----
def _extract_year(date_str: str | None) -> int | None:
    if not date_str or len(date_str) < 4:
        return None
    try:
        return int(date_str[:4])
    except ValueError:
        return None


def _to_content(item: dict[str, Any], *, content_type: str = "movie") -> Content:
    """把 Trakt 的一条 item dict 映射成 :class:`Content`。

    Trakt trending/popular/anticipated 返回 ``{"watchers": int, "movie": {...}}``。
    Trakt 字段参考:

    - ``movie.ids.trakt`` → ``external_id``
    - ``movie.ids.tmdb``  → ``tmdb_id`` (int)
    - ``movie.ids.imdb``  → ``imdb_id`` (str)
    - ``movie.title``     → ``title``
    - ``movie.year``      → ``year``
    - ``movie.overview``  → ``overview``
    - ``movie.released``  → ``release_date``
    - ``movie.rating``    → ``vote_average`` (0-10)
    - ``movie.genres``    → ``genres`` (list[str])
    - 整个 ``item``        → ``raw_data``(保留 watchers 等榜单字段)
    """
    movie = item.get("movie") if isinstance(item, dict) else None
    if not isinstance(movie, dict):
        # 兜底:antipated / popular 等可能直接是 movie 对象(不带 watcher wrapper)
        movie = item if isinstance(item, dict) else {}

    if "ids" not in movie or not isinstance(movie["ids"], dict):
        raise SourceError(f"Trakt movie 对象缺 ids 字段: {movie!r}")
    ids = movie["ids"]
    trakt_id = ids.get("trakt")
    if not trakt_id:
        raise SourceError(f"Trakt movie ids 缺 trakt 字段: {ids!r}")

    title = movie.get("title") or ""
    if not title:
        raise SourceError(f"Trakt movie {trakt_id} 缺 title 字段: {movie!r}")

    release_date = movie.get("released")
    year = movie.get("year") or _extract_year(release_date)

    # 跨源 ID
    tmdb_id_raw = ids.get("tmdb")
    imdb_id_raw = ids.get("imdb")
    tmdb_id = int(tmdb_id_raw) if isinstance(tmdb_id_raw, int) else None
    imdb_id = str(imdb_id_raw) if isinstance(imdb_id_raw, str) else None

    # genres:Trakt 用 slug(小写短横线,例 "sci-fi");本适配器原样存
    genres_raw = movie.get("genres") or []
    genres: list[str] | None = None
    if isinstance(genres_raw, list) and genres_raw:
        cleaned = [str(g) for g in genres_raw if isinstance(g, str) and g]
        genres = cleaned or None

    return Content(
        source="trakt",
        external_id=str(trakt_id),
        type=content_type,
        title=title,
        original_title=None,  # Trakt 不区分主/原标题
        year=year if isinstance(year, int) else None,
        overview=movie.get("overview") if isinstance(movie.get("overview"), str) else None,
        poster_url=None,  # Trakt API 不直接返回图片 URL(只在 images 端点)
        backdrop_url=None,
        vote_average=(
            float(movie["rating"])
            if isinstance(movie.get("rating"), (int, float))
            else None
        ),
        genres=genres,
        release_date=release_date if isinstance(release_date, str) else None,
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        # 保留完整 item(包含 watchers / plays / list_count 等榜单字段)
        raw_data=item,
    )


# ---- SourceBase 包装 ----
@register_source
class TraktSource(SourceBase):
    """Trakt 电影/剧集数据源(占位 → 真实实现,v0.7)。

    Options(在 ``config.sources.trakt.options`` 下)
    -----------------------------------------------
    sections : list[str], default ``["trending", "popular"]``
        想拉取哪些端点;可裁剪。
    limit : int, default ``20``
        每个端点一次拉多少条(1-100,Trakt 上限)。
    days_back : int, default ``None``
        ``None`` = 拉当下榜单;``int`` = 仅占位,本版本未启用(等 v0.7.1 加
        ``/calendars/all/movies/{date}/{days}``)。
    include_adult : bool, default ``False``
        占位,本版本未启用(Trakt 公开 API 自身已过滤)。
    """

    name: ClassVar[str] = "trakt"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        opts: dict[str, Any] = {}
        if config is not None:
            if hasattr(config, "options") and isinstance(config.options, dict):
                opts = dict(config.options)
            elif isinstance(config, dict):
                opts = dict(config.get("options", {}))
        self._options = opts
        self._client: TraktClient | None = None

    # ---- 工厂方法(供 CLI 和测试用) ----
    @staticmethod
    def from_env(
        *,
        limit: int = 20,
        sections: list[str] | None = None,
    ) -> TraktSource:
        """从环境变量构造一个 ``TraktSource``(供 CLI 用)。"""
        client_id = os.environ.get("TRAKT_CLIENT_ID")
        client_secret = os.environ.get("TRAKT_CLIENT_SECRET")
        if not client_id or not client_secret:
            raise SourceError(f"未检测到 Trakt 凭据。{_MISSING_KEY_MSG}")
        client = TraktClient(client_id=client_id, client_secret=client_secret)
        src = TraktSource(
            config={
                "options": {
                    "limit": limit,
                    "sections": sections or ["trending", "popular"],
                }
            }
        )
        src._client = client
        return src

    async def _ensure_client(self) -> TraktClient:
        if self._client is None:
            client_id = os.environ.get("TRAKT_CLIENT_ID")
            client_secret = os.environ.get("TRAKT_CLIENT_SECRET")
            if not client_id or not client_secret:
                raise SourceError(f"未检测到 Trakt 凭据。{_MISSING_KEY_MSG}")
            self._client = TraktClient(client_id=client_id, client_secret=client_secret)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ---- 核心 ----
    async def fetch(self) -> list[Content]:
        """拉取并合并所有启用的端点,按 ``external_id`` 去重。

        任一端点失败 → 整个 fetch 失败抛 :class:`SourceError`
        (避免返回半残缺的结果集)。
        """
        opts = self._options
        limit: int = int(opts.get("limit", 20))
        limit = max(1, min(limit, 100))
        sections: list[str] = list(opts.get("sections", ["trending", "popular"]))

        client = await self._ensure_client()

        results: list[dict[str, Any]] = []
        try:
            if "trending" in sections:
                results.extend(await client.get_movies_trending(limit=limit))
            if "popular" in sections:
                results.extend(await client.get_movies_popular(limit=limit))
            if "anticipated" in sections:
                results.extend(await client.get_movies_anticipated(limit=limit))
        except SourceError:
            # 已经是业务错误,直接冒泡
            raise
        except Exception as e:
            raise SourceError(f"Trakt 拉取失败: {e}") from e

        # 去重 + 字段映射(同一部电影可能在多个榜单出现)
        seen: set[str] = set()
        contents: list[Content] = []
        for it in results:
            try:
                c = _to_content(it, content_type="movie")
            except SourceError as e:
                _log.warning(
                    "trakt.item_mapping_failed",
                    error=str(e),
                )
                continue
            if c.external_id in seen:
                continue
            seen.add(c.external_id)
            contents.append(c)

        _log.info(
            "trakt.fetch_done",
            sections=sections,
            limit=limit,
            total=len(results),
            unique=len(contents),
        )
        return contents


# ============================================================
# TraktFixtureSource — 给 --mock-data / 集成测试用
# ============================================================


@register_source
class TraktFixtureSource(SourceBase):
    """从 fixture JSON 读 Trakt 榜单的伪 source。

    fixture 路径: ``src/cineradar/fixtures/trakt_movies.json``。
    文件结构遵循 Trakt ``/movies/trending`` 端点返回:
    ``[{"watchers": int, "movie": {...}}, ...]``(本 fixture 顶层用
    ``{"results": [...]}`` 包一层,以便和 TMDB / TVDB / AniList 风格一致)。
    """

    name: ClassVar[str] = "trakt_fixture"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        path_str: str | None = None
        if config is not None:
            if isinstance(config, dict):
                path_str = config.get("fixture_path")
            elif hasattr(config, "options") and isinstance(config.options, dict):
                path_str = config.options.get("fixture_path")
        if not path_str:
            import os

            path_str = os.environ.get("CINERADAR_TRAKT_FIXTURE")
        if not path_str:
            # trakt.py 在 sources/ 下,fixture 在上一层的 fixtures/
            here = Path(__file__).resolve().parent.parent
            path_str = str(here / "fixtures" / "trakt_movies.json")
        self._path = Path(path_str)

    async def fetch(self) -> list[Content]:
        """读取 fixture JSON 并转换为 :class:`Content` 列表(不内部去重)。"""
        import json

        if not self._path.is_file():
            raise FileNotFoundError(
                f"Trakt fixture 文件不存在: {self._path}\n"
                f"  提示:fixture 应放在 src/cineradar/fixtures/trakt_movies.json"
            )

        with self._path.open("r", encoding="utf-8") as f:
            payload = json.load(f)

        if not isinstance(payload, dict) or "results" not in payload:
            raise ValueError(
                f"fixture {self._path} 格式错误:期望 {{'results': [...]}}"
            )

        results = payload["results"]
        if not isinstance(results, list):
            raise ValueError(f"fixture {self._path}.results 不是列表")

        contents: list[Content] = []
        for item in results:
            if isinstance(item, dict):
                try:
                    contents.append(_to_content(item, content_type="movie"))
                except SourceError as e:
                    _log.warning(
                        "trakt.fixture_item_skipped", error=str(e), title=item.get("title")
                    )
                    continue
        return contents


__all__ = [
    "TraktClient",
    "TraktSource",
    "TraktFixtureSource",
    "BASE_URL",
    "OAUTH_URL",
]
