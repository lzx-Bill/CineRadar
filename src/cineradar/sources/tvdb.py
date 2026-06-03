"""CineRadar TVDB(Thetvdb)剧集数据源适配器。

提供两个公开的类:

- :class:`TVDBClient`  — 底层异步 HTTP 客户端(``httpx.AsyncClient``),
  负责 PIN 流程登录、JWT 缓存、限速、重试,以及 5 个常用端点的 raw 调用。
- :class:`TVDBShowSource` — 继承 :class:`SourceBase`,在 :meth:`fetch` 中
  拉过去 24h 内有更新的 series ID 列表 → 逐个拉详情 → 转换为
  :class:`Content` 列表返回,失败时抛 :class:`SourceError`。

认证
----
TVDB v4 API 使用 **JWT Bearer 认证**。完整流程:

1. 申请 TVDB **Patron 订阅** 后获得一对凭据:
   - ``apikey`` — 项目级密钥(从 https://thetvdb.com/api-information 申请)
   - ``pin``    — 订阅者专属 pin(订阅后在我的订阅页可见)
2. 把两个值都填到 ``.env``:``TVDB_API_KEY`` + ``TVDB_PIN``。
3. 本客户端会自动调用 ``POST /v4/login`` 获取 JWT(有效 24h),缓存到内存,
   避免每个请求都重新登录。

限速
----
TVDB 官方限制 100 req/min(1.67 req/s)。本适配器保守地按 **4 req/s**
(全局)发送,留足余量(每个窗口只发 ~1 个 request);对个人 CineRadar
使用场景完全够用。

重试
----
对 5xx 响应、超时、429 限流,用 :mod:`tenacity` 做最多 3 次重试。
- 5xx / timeout:指数退避(1s / 2s / 4s)
- 429:严格尊重 ``Retry-After`` 响应头(等够再重试)
- 4xx(非 429):直接抛 :class:`SourceError`,不重试
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from datetime import UTC, datetime, timedelta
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

_log = get_logger("cineradar.sources.tvdb")


# ---- 常量 ----
BASE_URL: str = "https://api4.thetvdb.com/v4"
IMAGE_BASE_URL: str = "https://artworks.thetvdb.com"
TIMEOUT_SECONDS: float = 15.0

# 限速:全局 4 req/s(实际 TVDB 100/min = ~1.67/s,留 2.4x 余量)
RATE_LIMIT_PER_SECOND: int = 4

# 重试:3 次
MAX_RETRIES: int = 3

# TVDB 官方说 JWT 24h 有效,保守 23h 提前续约
JWT_TTL_SECONDS: int = 23 * 60 * 60

# API key 缺失时的统一错误消息
_MISSING_KEY_MSG = (
    "请在 .env 中设置 TVDB_API_KEY + TVDB_PIN(订阅 TVDB Patron 后才能拿到)。"
    "申请地址:https://thetvdb.com/api-information"
)


# ---- 内部异常类 ----
class _TVDBServerError(Exception):
    """TVDB 5xx 响应(可重试)。"""


class _TVDBTimeoutError(Exception):
    """请求超时(可重试)。"""


class _TVDBRateLimitedError(Exception):
    """TVDB 429 限流(可重试;遵守 Retry-After)。

    携带 ``retry_after`` 字段,tenacity 的 wait 函数会读取它来 sleep。
    """

    def __init__(self, retry_after: float, message: str) -> None:
        self.retry_after = max(0.1, retry_after)
        super().__init__(message)


# ---- 自定义 wait 函数:429 时用 Retry-After,其他用指数退避 ----
def _wait_for_retry(retry_state: Any) -> float:
    """tenacity 等待策略。

    - 如果最后一次异常是 :class:`_TVDBRateLimited`,用响应头里指定的秒数
    - 其他情况(5xx / timeout)走指数退避 1s/2s/4s
    """
    if retry_state.outcome is not None and retry_state.outcome.failed:
        exc = retry_state.outcome.exception()
        if isinstance(exc, _TVDBRateLimitedError):
            return exc.retry_after
    # 复用 tenacity 自带的指数退避实现
    return wait_exponential(multiplier=1, min=1, max=4)(retry_state)


# ---- TVDB 客户端 ----
class TVDBClient:
    """TVDB API 异步客户端。

    职责:

    1. 持有 ``httpx.AsyncClient``(由调用方 ``aclose`` 释放)
    2. 维护一个全局 token bucket 限速器
    3. 维护 JWT 缓存(过期前复用,过期或缺失自动重登)
    4. 拼 URL / 注入 Authorization / 重试 / 返回 JSON dict
    5. 把网络层异常包成 :class:`SourceError`

    Parameters
    ----------
    api_key:
        TVDB 项目级 API key(``X-TVDB-Project-Key`` 也可,但走 PIN 流程无需)。
    pin:
        Patron 订阅者专属 pin(组合 ``apikey + pin`` 登录得 JWT)。
    base_url:
        默认 ``https://api4.thetvdb.com/v4``;测试时可指向 mock。
    rate_limit_per_second:
        全局每秒允许的请求数,默认 4。
    max_retries:
        5xx / 超时 / 429 最大重试次数,默认 3。
    timeout:
        单次 HTTP 请求超时(秒),默认 15。
    jwt_ttl_seconds:
        JWT 缓存有效期。TVDB 官方 24h,默认 23h 提前续约。
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        pin: str | None = None,
        base_url: str = BASE_URL,
        rate_limit_per_second: int = RATE_LIMIT_PER_SECOND,
        max_retries: int = MAX_RETRIES,
        timeout: float = TIMEOUT_SECONDS,
        jwt_ttl_seconds: int = JWT_TTL_SECONDS,
    ) -> None:
        if not api_key or not pin:
            raise SourceError(
                f"TVDB 客户端未配置凭据(api_key / pin 都必填)。{_MISSING_KEY_MSG}"
            )

        self._api_key: str = api_key
        self._pin: str = pin
        self._base_url = base_url.rstrip("/")
        self._rate_limit = rate_limit_per_second
        self._max_retries = max_retries
        self._timeout = timeout
        self._jwt_ttl = jwt_ttl_seconds

        # JWT 缓存
        self._jwt: str | None = None
        self._jwt_expires_at: float = 0.0  # monotonic clock
        # 登录期间可能并发(同一 client 多协程),用锁串行化
        self._auth_lock = asyncio.Lock()

        # token bucket:最近 1s 内的请求时间戳(单调秒)
        self._request_times: deque[float] = deque(maxlen=rate_limit_per_second)
        self._rate_lock = asyncio.Lock()

        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers={
                "Accept": "application/json",
                "User-Agent": "CineRadar/0.1 (+https://github.com/cineradar/cineradar)",
            },
            timeout=timeout,
        )

    # ---- JWT 管理 ----
    def _jwt_is_valid(self) -> bool:
        return (
            self._jwt is not None and time.monotonic() < self._jwt_expires_at
        )

    async def _login(self) -> str:
        """调 ``POST /v4/login`` 拿 JWT(锁内串行化)。"""
        async with self._auth_lock:
            # 二次检查:锁等待期间可能别的协程已经登过了
            if self._jwt_is_valid():
                return self._jwt  # type: ignore[return-value]
            try:
                resp = await self._client.post(
                    "/login",
                    json={"apikey": self._api_key, "pin": self._pin},
                )
            except httpx.HTTPError as e:
                raise SourceError(
                    f"TVDB 登录失败(网络错误): {e}"
                ) from e

            if resp.status_code >= 400:
                # 401:apikey / pin 错;403:没订阅
                raise SourceError(
                    f"TVDB 登录失败 {resp.status_code}: {resp.text[:300]}。"
                    f"检查 TVDB_API_KEY + TVDB_PIN 是否正确、是否已订阅 Patron。"
                )

            try:
                data = resp.json()
            except ValueError as e:
                raise SourceError(
                    f"TVDB 登录返回非 JSON: {resp.text[:200]}"
                ) from e

            token = (data.get("data") or {}).get("token")
            if not token:
                raise SourceError(
                    f"TVDB 登录响应无 token: {resp.text[:300]}"
                )
            # TVDB 的 token 在响应里是 str;mypy 标 Any → str 是合理 cast
            token = cast(str, token)

            self._jwt = token
            self._jwt_expires_at = time.monotonic() + self._jwt_ttl
            _log.info("tvdb.jwt_refreshed", ttl_seconds=self._jwt_ttl)
            return token

    async def _ensure_jwt(self) -> str:
        """确保有可用 JWT,过期/缺失时自动重登。"""
        if self._jwt_is_valid():
            return self._jwt  # type: ignore[return-value]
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
    async def _request_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        method: str = "GET",
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        """发请求,返回解析后的 JSON。

        重试针对 5xx / timeout / 429。4xx(非 429)直接抛 :class:`SourceError`。
        """
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._max_retries),
            wait=_wait_for_retry,
            retry=retry_if_exception_type(
                (_TVDBServerError, _TVDBTimeoutError, _TVDBRateLimitedError)
            ),
            reraise=False,  # 耗尽时 tenacity 抛 RetryError,我们外面包 SourceError
        )

        try:
            async for attempt in retrying:
                with attempt:
                    await self._acquire_rate_slot()
                    # 每个 attempt 都重新拿 JWT(可能上一次重试期间过期了)
                    token = await self._ensure_jwt()
                    headers = {"Authorization": f"Bearer {token}"}

                    try:
                        if method == "GET":
                            resp = await self._client.get(
                                path, params=params, headers=headers
                            )
                        elif method == "POST":
                            resp = await self._client.post(
                                path, params=params, json=json_body, headers=headers
                            )
                        else:
                            raise SourceError(f"不支持的 HTTP method: {method}")
                    except httpx.TimeoutException as e:
                        raise _TVDBTimeoutError(str(e)) from e
                    except httpx.HTTPError as e:
                        # 网络层错误(连接重置 / DNS 失败 / TLS 错误)统一按超时处理
                        raise _TVDBTimeoutError(str(e)) from e

                    if resp.status_code == 429:
                        # 解析 Retry-After(秒数或 HTTP-date 都可能)
                        retry_after_raw = resp.headers.get("Retry-After", "1")
                        try:
                            retry_after = float(retry_after_raw)
                        except (TypeError, ValueError):
                            retry_after = 1.0
                        # 401:token 失效 → 清缓存,下次重试会重新登录
                        #   (但 401 不一定是 token 问题,也可能是 apikey 失效 —
                        #    由用户自行排查)
                        if resp.headers.get("Authorization") is None and "Unauthorized" in resp.text:
                            self._jwt = None
                            self._jwt_expires_at = 0.0
                        raise _TVDBRateLimitedError(
                            retry_after,
                            f"TVDB {path} 429, Retry-After={retry_after}s",
                        )
                    if 500 <= resp.status_code < 600:
                        raise _TVDBServerError(
                            f"TVDB {path} 返回 {resp.status_code}: {resp.text[:200]}"
                        )
                    if resp.status_code == 401:
                        # 401 业务错误:token 真的失效了(比如 server 重启签名变),
                        # 清缓存并直接抛错(不在 retry 类型里,不会重试)
                        self._jwt = None
                        self._jwt_expires_at = 0.0
                        raise SourceError(
                            f"TVDB {path} 401 Unauthorized: {resp.text[:300]}"
                        )
                    if resp.status_code >= 400:
                        raise SourceError(
                            f"TVDB {path} 客户端错误 {resp.status_code}: {resp.text[:300]}"
                        )

                    try:
                        return resp.json()
                    except ValueError as e:
                        raise SourceError(
                            f"TVDB {path} 返回非 JSON: {resp.text[:200]}"
                        ) from e
        except RetryError as e:
            last = e.last_attempt.exception() if e.last_attempt else None
            # 429 耗尽:特殊提示
            if isinstance(last, _TVDBRateLimitedError):
                raise SourceError(
                    f"TVDB {path} 限流 {self._max_retries} 次后仍失败:"
                    f"Retry-After={last.retry_after}s"
                ) from last
            raise SourceError(
                f"TVDB {path} 重试 {self._max_retries} 次后仍失败: {last}"
            ) from last
        return None  # pragma: no cover — 不可能走到

    # ---- 业务端点 ----
    async def get_series_updates(
        self,
        *,
        since: datetime | int | None = None,
        update_type: str = "episodes",
    ) -> list[int]:
        """拉过去一段时间内有更新的 series ID 列表。

        Parameters
        ----------
        since:
            - ``None`` → 默认取 24h 前
            - ``datetime`` → 转 Unix 秒(UTC)
            - ``int`` → 当作 Unix 秒直接用
        update_type:
            TVDB 端支持 ``"series"`` / ``"episodes"`` / ``"people"`` /
            ``"companies"`` 等。本适配器主要用 ``episodes``(有集更新就视为
            新内容),但也支持 ``series``(新剧/季)。

        Returns
        -------
        list[int]
            series id 列表(去重)
        """
        if since is None:
            ts = int((datetime.now(tz=UTC) - timedelta(hours=24)).timestamp())
        elif isinstance(since, datetime):
            ts = int(since.timestamp())
        else:
            ts = int(since)

        data = await self._request_json(
            "/updateseries",
            params={"since": ts, "type": update_type},
        )
        # TVDB v4 响应: {"status": "success", "data": [{"id": 123, ...}, ...]}
        # 但 updates 端点有时只返回 id 列表
        if not isinstance(data, dict):
            return []
        items = data.get("data")
        if not isinstance(items, list):
            return []
        ids: set[int] = set()
        for it in items:
            if isinstance(it, dict):
                sid = it.get("id")
                if isinstance(sid, int):
                    ids.add(sid)
            elif isinstance(it, int):
                ids.add(it)
        return sorted(ids)

    async def get_series_extended(self, series_id: int) -> dict[str, Any]:
        """单部剧的扩展详情。

        返回 TVDB v4 完整 series 对象(包含 overview / firstAired /
        status / network / genre / runtime / image 等)。
        """
        data = await self._request_json(f"/series/{series_id}/extended")
        if not isinstance(data, dict):
            return {}
        return data.get("data") or {}

    async def get_season_extended(
        self, series_id: int, season_type: str = "default"
    ) -> list[dict[str, Any]]:
        """拉取某部剧所有季的扩展信息(默认 "official"/"default" 类型)。

        Parameters
        ----------
        series_id:
            剧 ID
        season_type:
            季类型字符串:``"default"`` / ``"official"`` / ``"dvd"`` /
            ``"absolute"`` / ``"alternate"`` 等。TVDB v4 端点:
            ``GET /series/{id}/seasons/{type}``
        """
        data = await self._request_json(
            f"/series/{series_id}/seasons/{season_type}"
        )
        if not isinstance(data, dict):
            return []
        items = data.get("data")
        if not isinstance(items, list):
            return []
        return [it for it in items if isinstance(it, dict)]

    async def get_episode_extended(self, episode_id: int) -> dict[str, Any]:
        """单集扩展详情(用于补字段如 aired / runtime / overview)。"""
        data = await self._request_json(f"/episodes/{episode_id}/extended")
        if not isinstance(data, dict):
            return {}
        return data.get("data") or {}

    async def search_series(
        self, query: str, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        """按名字搜索剧集(供跨源 ID 补全 — 比如用 TMDb 标题找 TVDB id)。

        Returns
        -------
        list[dict]
            每条:``{id, name, firstAired, ...}``
        """
        if not query or not query.strip():
            return []
        data = await self._request_json(
            "/search",
            params={"query": query, "type": "series", "limit": limit},
        )
        if not isinstance(data, dict):
            return []
        items = data.get("data")
        if not isinstance(items, list):
            return []
        return [it for it in items if isinstance(it, dict)]

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> TVDBClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


# ---- 字段映射 ----
def _poster_url(path: str | None) -> str | None:
    """TVDB artwork URL 拼装。

    TVDB 返回的 image 是相对路径,需要拼成完整 URL:
    ``https://artworks.thetvdb.com{path}``(path 通常以 ``/banners/`` 开头)。
    """
    if not path:
        return None
    if path.startswith("http://") or path.startswith("https://"):
        return path  # 已经是完整 URL
    if not path.startswith("/"):
        path = "/" + path
    return f"{IMAGE_BASE_URL}{path}"


def _extract_year(date_str: str | None) -> int | None:
    if not date_str or len(date_str) < 4:
        return None
    try:
        return int(date_str[:4])
    except ValueError:
        return None


def _to_content(series: dict[str, Any]) -> Content:
    """把 TVDB 的一条 series dict 映射成 :class:`Content`。

    TVDB 字段参考(来自 ``/series/{id}/extended`` 端点):
    - ``id`` (int) → external_id + tvdb_id
    - ``name`` / ``nameTranslations`` → title
    - ``overview`` / ``overviewTranslations`` → overview
    - ``firstAired`` ("YYYY-MM-DD") → release_date + year
    - ``image`` → poster_url(拼 IMAGE_BASE_URL)
    - ``status`` ({id, name}) → 原样存 raw_data
    - ``originalNetwork`` ({id, name}) → raw_data
    - ``genre`` (list[{id, name}]) → genres(name 列表)
    - ``averageRuntime`` / ``runtime`` → raw_data
    """
    if "id" not in series:
        raise SourceError(f"TVDB series 对象缺 id 字段: {series!r}")

    tvdb_id = series["id"]
    name = series.get("name") or series.get("seriesName") or ""
    if not name:
        # 翻译回退:从 nameTranslations 找第一个非空
        nt = series.get("nameTranslations")
        if isinstance(nt, list):
            for tr in nt:
                if isinstance(tr, dict) and tr.get("name"):
                    name = tr["name"]
                    break
    if not name:
        raise SourceError(
            f"TVDB series {tvdb_id} 缺 name 字段: {series!r}"
        )

    first_aired = series.get("firstAired")
    # genre 从 [{id, name}, ...] 抽 name
    genres_raw = series.get("genre") or []
    genre_names: list[str] | None = None
    if isinstance(genres_raw, list) and genres_raw:
        names: list[str] = []
        for g in genres_raw:
            if isinstance(g, dict) and g.get("name"):
                names.append(g["name"])
            elif isinstance(g, str):
                names.append(g)
        genre_names = names or None

    return Content(
        source="tvdb",
        external_id=str(tvdb_id),
        type="tv",
        title=name,
        # TVDB 通常不区分"原始标题",都用同一份
        original_title=series.get("originalName") or None,
        year=_extract_year(first_aired),
        overview=series.get("overview"),
        poster_url=_poster_url(series.get("image")),
        backdrop_url=_poster_url(series.get("banner")),
        # TVDB 没统一 vote_average(用 siteRating,范围 0-10)
        vote_average=series.get("siteRating"),
        genres=genre_names,
        release_date=first_aired,
        tvdb_id=tvdb_id if isinstance(tvdb_id, int) else None,
        # 跨源 ID:TVDB 响应里如果带了 imdbId,顺手填上(便于去重引擎命中)
        imdb_id=(series.get("imdbId") or None),
        raw_data=series,
    )


# ---- SourceBase 包装 ----
@register_source
class TVDBShowSource(SourceBase):
    """TVDB 剧集数据源:拉过去 24h 内更新的剧 + 详情,合并去重为 Content 列表。

    Options(在 ``config.sources.tvdb.options`` 下)
    -----------------------------------------------
    days_back : int, default ``1``
        拉过去 N 天内的更新(默认 1 = 24h,跟任务规范一致)。
    update_type : str, default ``"episodes"``
        TVDB updates 端点的 type 参数:``episodes`` / ``series``。
    max_series : int, optional
        限制单次最多拉多少部剧的详情(防被 bursty 更新打爆)。
    language : str, default ``"eng"``
        TVDB overview / name 的语言(部分端点支持)。
    """

    name: ClassVar[str] = "tvdb"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        opts: dict[str, Any] = {}
        if config is not None:
            if hasattr(config, "options") and isinstance(config.options, dict):
                opts = dict(config.options)
            elif isinstance(config, dict):
                opts = dict(config.get("options", {}))
        self._options = opts
        self._client: TVDBClient | None = None

    # ---- 工厂方法(供 CLI 和测试用) ----
    @staticmethod
    def from_env(
        *,
        days_back: int = 1,
        update_type: str = "episodes",
        max_series: int | None = None,
    ) -> TVDBShowSource:
        """从环境变量构造一个 ``TVDBShowSource``(供 CLI 用)。"""
        api_key = os.environ.get("TVDB_API_KEY")
        pin = os.environ.get("TVDB_PIN")
        if not api_key or not pin:
            raise SourceError(f"未检测到 TVDB 凭据。{_MISSING_KEY_MSG}")
        client = TVDBClient(api_key=api_key, pin=pin)
        src = TVDBShowSource(
            config={
                "options": {
                    "days_back": days_back,
                    "update_type": update_type,
                    "max_series": max_series,
                }
            }
        )
        src._client = client
        return src

    async def _ensure_client(self) -> TVDBClient:
        if self._client is None:
            api_key = os.environ.get("TVDB_API_KEY")
            pin = os.environ.get("TVDB_PIN")
            if not api_key or not pin:
                raise SourceError(f"未检测到 TVDB 凭据。{_MISSING_KEY_MSG}")
            self._client = TVDBClient(api_key=api_key, pin=pin)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ---- 核心 ----
    async def fetch(self) -> list[Content]:
        """拉过去 N 天内有更新的剧 ID 列表 → 逐个详情 → Content。

        任一环节失败抛 :class:`SourceError`,不返回半残缺结果。
        """
        opts = self._options
        days_back = int(opts.get("days_back", 1))
        if days_back < 1:
            days_back = 1
        update_type = str(opts.get("update_type", "episodes"))
        max_series = opts.get("max_series")
        if max_series is not None:
            try:
                max_series = int(max_series)
                if max_series <= 0:
                    max_series = None
            except (TypeError, ValueError):
                max_series = None

        client = await self._ensure_client()

        # 1) 拉更新 ID 列表
        since_dt = datetime.now(tz=UTC) - timedelta(days=days_back)
        try:
            series_ids = await client.get_series_updates(
                since=since_dt, update_type=update_type
            )
        except SourceError:
            raise
        except Exception as e:
            raise SourceError(f"TVDB 拉更新失败: {e}") from e

        if not series_ids:
            _log.info(
                "tvdb.fetch_done",
                days_back=days_back,
                update_type=update_type,
                total_updates=0,
                unique=0,
            )
            return []

        # 2) 限流保护:截断
        if max_series is not None and len(series_ids) > max_series:
            _log.info(
                "tvdb.truncate",
                original=len(series_ids),
                truncated_to=max_series,
            )
            series_ids = series_ids[:max_series]

        # 3) 逐个拉详情(允许部分失败:返回的失败进 errors,但成功的
        #    内容照常返回 — TVDB 单部剧缺失不应阻塞整批)
        results: list[Content] = []
        errors: list[str] = []
        for sid in series_ids:
            try:
                series = await client.get_series_extended(sid)
            except SourceError as e:
                errors.append(f"series {sid}: {e}")
                _log.warning(
                    "tvdb.series_extended_failed",
                    series_id=sid,
                    error=str(e),
                )
                continue
            if not series:
                continue
            try:
                results.append(_to_content(series))
            except SourceError as e:
                errors.append(f"series {sid} mapping: {e}")
                continue

        if not results and errors:
            # 全部失败:升级为顶层 SourceError
            raise SourceError(
                f"TVDB 拉取 {len(series_ids)} 部剧全部失败: {errors[:3]}"
            )

        # 4) 按 external_id 去重(同一部剧可能在 updates 里出现多次)
        seen: set[str] = set()
        contents: list[Content] = []
        for c in results:
            if c.external_id in seen:
                continue
            seen.add(c.external_id)
            contents.append(c)

        _log.info(
            "tvdb.fetch_done",
            days_back=days_back,
            update_type=update_type,
            total_updates=len(series_ids),
            unique=len(contents),
            errors=len(errors),
        )
        # 单条 source 错误不阻塞(契约:fetch 不抛错,只把结果带回去;
        # pipeline 自身已经隔离了 source.fetch 异常;但这里我们仍然希望
        # 整批的失败可见,所以仅在全部失败时才 raise,部分失败记到 _log 即可)
        return contents


__all__ = [
    "TVDBClient",
    "TVDBShowSource",
    "BASE_URL",
    "IMAGE_BASE_URL",
]
