"""飞书(Lark)通知渠道。

通过飞书自定义机器人 Webhook 推送 CineRadar 新片通知。直接用
``httpx.AsyncClient`` 调用 REST 端点,避免引入额外 SDK。

主要能力
--------
- 交互式卡片消息(``msg_type=interactive``)— 标题 + 字段 + 海报按钮
- 签名校验(secret 模式,可选)— ``HMAC-SHA256`` + Base64
- 多 Webhook 同步推送(用英文逗号分隔)
- 飞书官方频率限制 5 req/秒,内部 200ms 间隔
- ``tenacity`` 重试 3 次,对 429 / 5xx 自动重试
- 失败返回 ``False``,不抛异常(由 ``ContentNotified`` 兜底)

参考:https://open.feishu.cn/document/client-docs/bot-v3/use-custom-bots-in-feishu
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import time
from collections import deque
from datetime import datetime
from typing import Any, ClassVar, cast

import httpx
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from cineradar.db_models import Content
from cineradar.exceptions import NotifierError
from cineradar.logger import get_logger
from cineradar.notifiers.base import NotifierBase, register_notifier

logger = get_logger(__name__)


# ============================================================
# Constants
# ============================================================

# 飞书官方公开的机器人 Webhook 限流是 5 req/秒
DEFAULT_RATE_LIMIT_PER_SECOND = 5
# 在两次发送之间强制等 200ms,凑出 5 req/秒 的硬性间隔
DEFAULT_INTERVAL_SECONDS = 0.2
DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_TIMEOUT_SECONDS = 10.0

# 飞书卡片 schema 字符串常量,避免拼写错
CARD_HEADER_TITLE = "🎬 新片速递"
CARD_TAG_PLAIN = "plain_text"
CARD_TAG_LARK_MD = "lark_md"
CARD_TAG_DIV = "div"
CARD_TAG_ACTION = "action"
CARD_TAG_BUTTON = "button"


# ============================================================
# Sliding-window rate limiter
# ============================================================


class _SlidingWindowLimiter:
    """简单的滑动窗口速率限制器,单进程内全局共享。

    在每秒钟窗口内最多允许 ``max_per_second`` 次 ``acquire()``,
    超出时阻塞到最早的请求"过期"。
    """

    def __init__(self, max_per_second: float) -> None:
        if max_per_second <= 0:
            raise ValueError("max_per_second must be > 0")
        self._max = float(max_per_second)
        self._lock = asyncio.Lock()
        self._timestamps: deque[float] = deque()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            cutoff = now - 1.0
            while self._timestamps and self._timestamps[0] < cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) >= self._max:
                wait_time = self._timestamps[0] + 1.0 - now
                if wait_time > 0:
                    await asyncio.sleep(wait_time)
                    now = time.monotonic()
                    cutoff = now - 1.0
                    while self._timestamps and self._timestamps[0] < cutoff:
                        self._timestamps.popleft()
            self._timestamps.append(now)


# ============================================================
# Retryable errors and wait strategy
# ============================================================


class _RetryableError(Exception):
    """触发 tenacity 重试的内部异常(429 / 5xx)。"""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        super().__init__(message)


def _wait_with_retry_after(retry_state: RetryCallState) -> float:
    """自定义 wait 策略:若 429 带 ``Retry-After`` 则尊重之,否则指数退避。"""
    if retry_state.outcome is not None and retry_state.outcome.failed:
        exc = retry_state.outcome.exception()
        if isinstance(exc, _RetryableError) and exc.retry_after is not None:
            return float(exc.retry_after)
    return float(wait_exponential(multiplier=1, min=1, max=10)(retry_state))


# ============================================================
# Signature (Feishu secret mode)
# ============================================================


def _compute_sign(secret: str, timestamp: int) -> str:
    """计算飞书签名。

    参考:https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot#5a0e0d78

    1. ``string_to_sign = f"{timestamp}\\n{secret}"``
    2. ``hmac_code = hmac.new(string_to_sign, sha256).hexdigest()``
    3. ``sign = base64(hmac_code)``
    """
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()
    return base64.b64encode(hmac_code.encode("utf-8")).decode("utf-8")


def _parse_retry_after(value: str | None) -> float | None:
    """解析 ``Retry-After`` 头(秒数)。"""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


# ============================================================
# Webhook URL parsing
# ============================================================


def _parse_webhook_urls(raw: Any) -> list[str]:
    """解析 ``FEISHU_WEBHOOK_URL`` 为 list[str]。

    支持三种形式:
    - 已是 list / tuple / set
    - 单个 URL
    - 多个 URL 用英文逗号分隔
    """
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    s = str(raw).strip()
    if not s:
        return []
    if "," in s:
        return [part.strip() for part in s.split(",") if part.strip()]
    return [s]


# ============================================================
# Feishu Notifier
# ============================================================


@register_notifier
class FeishuNotifier(NotifierBase):
    """飞书自定义机器人通知渠道。

    配置来源(优先级从高到低):
    1. 构造时传入 ``config`` 字典(``webhook_urls`` / ``secret`` / ``timeout``)
    2. 环境变量 ``FEISHU_WEBHOOK_URL`` / ``FEISHU_WEBHOOK_SECRET``

    ``FEISHU_WEBHOOK_URL`` 支持用英文逗号分隔多个 Webhook — 多机器人同时推送。
    签名校验在配置了 ``FEISHU_WEBHOOK_SECRET`` 时自动启用。
    """

    name: ClassVar[str] = "feishu"

    # 全局共享的速率限制器
    _rate_limiter: ClassVar[_SlidingWindowLimiter] = _SlidingWindowLimiter(
        max_per_second=DEFAULT_RATE_LIMIT_PER_SECOND
    )

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        resolved = self._resolve_config(config)
        self.webhook_urls: list[str] = resolved["webhook_urls"]
        self.secret: str | None = resolved.get("secret")
        self.timeout: float = float(resolved.get("timeout", DEFAULT_TIMEOUT_SECONDS))
        self.interval_seconds: float = float(
            resolved.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)
        )
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------
    # Config resolution
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_config(config: Any) -> dict[str, Any]:
        """Resolve config: prefer explicit dict, fall back to env vars.

        抛出 :class:`NotifierError` 表示配置缺失(由 CLI 层捕获并提示)。
        """
        if isinstance(config, dict):
            webhook_urls_raw: Any = (
                config.get("webhook_urls")
                or config.get("webhook_url")
                or config.get("webhookUrl")
                or os.environ.get("FEISHU_WEBHOOK_URL")
            )
            secret: str | None = (
                config.get("secret")
                or config.get("FEISHU_WEBHOOK_SECRET")
                or os.environ.get("FEISHU_WEBHOOK_SECRET")
                or None
            )
            timeout: float = float(config.get("timeout", DEFAULT_TIMEOUT_SECONDS))
            interval_seconds: float = float(
                config.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)
            )
        else:
            webhook_urls_raw = os.environ.get("FEISHU_WEBHOOK_URL")
            secret = os.environ.get("FEISHU_WEBHOOK_SECRET") or None
            timeout = DEFAULT_TIMEOUT_SECONDS
            interval_seconds = DEFAULT_INTERVAL_SECONDS

        if not webhook_urls_raw:
            raise NotifierError(
                "飞书 webhook URL 未配置:请设置 FEISHU_WEBHOOK_URL 环境变量"
                "(支持英文逗号分隔多个),或在初始化时通过 config 字典传入 webhook_urls"
            )

        webhook_urls = _parse_webhook_urls(webhook_urls_raw)
        if not webhook_urls:
            raise NotifierError("飞书 webhook URL 解析后为空")

        # 兜底:secret 是空串时按 None 处理
        if isinstance(secret, str):
            secret = secret.strip() or None

        return {
            "webhook_urls": webhook_urls,
            "secret": secret,
            "timeout": timeout,
            "interval_seconds": interval_seconds,
        }

    # ------------------------------------------------------------------
    # HTTP plumbing
    # ------------------------------------------------------------------

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @retry(
        stop=stop_after_attempt(DEFAULT_RETRY_ATTEMPTS),
        wait=_wait_with_retry_after,
        retry=retry_if_exception_type(_RetryableError),
        reraise=True,
    )
    async def _post_webhook(
        self,
        client: httpx.AsyncClient,
        webhook_url: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """单次 Webhook POST,内部被 tenacity 包裹以处理 429 / 5xx。"""
        resp = await client.post(webhook_url, json=payload)

        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
            logger.warning(
                "feishu_rate_limited",
                retry_after=retry_after,
            )
            raise _RetryableError("429 from feishu webhook", retry_after=retry_after)

        if 500 <= resp.status_code < 600:
            logger.warning(
                "feishu_server_error",
                status=resp.status_code,
            )
            raise _RetryableError(f"{resp.status_code} from feishu webhook")

        if resp.status_code >= 400:
            # 4xx 非 429 不重试:配置/参数问题
            body = resp.text
            logger.error(
                "feishu_client_error",
                status=resp.status_code,
                body=body[:500],
            )
            raise httpx.HTTPStatusError(
                f"Feishu webhook error {resp.status_code}: {body[:200]}",
                request=resp.request,
                response=resp,
            )

        # 飞书即使 2xx 也可能返回业务错误码(StatusCode != 0)
        try:
            data = resp.json()
        except Exception as e:  # noqa: BLE001
            logger.error(
                "feishu_invalid_json",
                error=str(e),
                body=resp.text[:500],
            )
            raise NotifierError(f"飞书返回非 JSON 响应: {resp.text[:200]}") from e

        # 飞书业务错误码约定:StatusCode == 0 表示成功
        # (非 0 也可能是参数错,这种不该重试)
        status_code = data.get("StatusCode", data.get("code", 0))
        if status_code != 0 and status_code != "0":
            msg = data.get("msg") or data.get("error", {}).get("message") or ""
            logger.error(
                "feishu_business_error",
                status_code=status_code,
                msg=msg,
            )
            raise NotifierError(f"飞书业务错误: code={status_code} msg={msg!r}")

        return cast(dict[str, Any], data)

    # ------------------------------------------------------------------
    # Message formatting
    # ------------------------------------------------------------------

    def _format_card(self, content: Content) -> dict[str, Any]:
        """构造飞书交互式卡片(``msg_type=interactive``)。

        结构:
            header: 🎬 新片速递
            elements:
                - div 字段网格(标题 / 评分 / 上映日 / TMDB id)
                - div 简介(超长截断)
                - action 海报按钮(可选)
        """
        title = content.title or "(无标题)"
        year = f" ({content.year})" if content.year else ""
        title_with_year = f"《{title}》{year}"

        # ---- 字段网格(分两行) ----
        # 第一行:标题(独占一行,is_short=False)
        # 第二行:评分 / 上映日 / TMDB id(短字段)
        fields: list[dict[str, Any]] = []

        # 主标题字段 — 用 lark_md 渲染成加粗
        fields.append(
            {
                "is_short": False,
                "text": {
                    "tag": CARD_TAG_LARK_MD,
                    "content": f"**{_safe_inline(title_with_year)}**",
                },
            }
        )

        if content.original_title:
            fields.append(
                {
                    "is_short": False,
                    "text": {
                        "tag": CARD_TAG_LARK_MD,
                        "content": f"*{_safe_inline(content.original_title)}*",
                    },
                }
            )

        # Meta 字段(尽量两两成行,用 is_short 走窄列)
        meta_pairs: list[tuple[str, str]] = []
        if content.vote_average is not None:
            meta_pairs.append(("⭐ 评分", f"**{content.vote_average:.1f}**/10"))
        if content.release_date:
            meta_pairs.append(("📅 上映", content.release_date))
        if content.tmdb_id is not None:
            meta_pairs.append(("🆔 TMDB", str(content.tmdb_id)))
        if content.year is not None and not content.release_date:
            meta_pairs.append(("📅 年份", str(content.year)))

        for label, value in meta_pairs:
            fields.append(
                {
                    "is_short": True,
                    "text": {
                        "tag": CARD_TAG_LARK_MD,
                        "content": f"**{label}**: {value}",
                    },
                }
            )

        elements: list[dict[str, Any]] = [
            {"tag": CARD_TAG_DIV, "fields": fields},
        ]

        # ---- 简介 ----
        if content.overview:
            truncated = content.overview[:300]
            suffix = "..." if len(content.overview) > 300 else ""
            # lark_md 换行用 \n,单行文本不需要
            elements.append(
                {
                    "tag": CARD_TAG_DIV,
                    "text": {
                        "tag": CARD_TAG_LARK_MD,
                        "content": truncated + suffix,
                    },
                }
            )

        # ---- 海报按钮 ----
        if content.poster_url:
            elements.append(
                {
                    "tag": CARD_TAG_ACTION,
                    "actions": [
                        {
                            "tag": CARD_TAG_BUTTON,
                            "text": {
                                "tag": CARD_TAG_PLAIN,
                                "content": "🎬 查看海报",
                            },
                            "type": "primary",
                            "url": content.poster_url,
                        }
                    ],
                }
            )

        return {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {
                        "tag": CARD_TAG_PLAIN,
                        "content": CARD_HEADER_TITLE,
                    }
                },
                "elements": elements,
            },
        }

    def _format_test_message(self) -> dict[str, Any]:
        """测试消息:无 Content 也能发,用于 CLI ``test-notify``。"""
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {
                        "tag": CARD_TAG_PLAIN,
                        "content": CARD_HEADER_TITLE,
                    }
                },
                "elements": [
                    {
                        "tag": CARD_TAG_DIV,
                        "fields": [
                            {
                                "is_short": False,
                                "text": {
                                    "tag": CARD_TAG_LARK_MD,
                                    "content": "**CineRadar 测试消息**",
                                },
                            },
                            {
                                "is_short": True,
                                "text": {
                                    "tag": CARD_TAG_LARK_MD,
                                    "content": f"**🕐 时间**: {ts}",
                                },
                            },
                        ],
                    },
                ],
            },
        }

    # ------------------------------------------------------------------
    # Public send API
    # ------------------------------------------------------------------

    def _build_payload(self, card: dict[str, Any]) -> dict[str, Any]:
        """把 card 包装成最终 POST payload,可选地加上签名。"""
        payload: dict[str, Any] = dict(card)
        if self.secret:
            ts = int(time.time())
            payload["timestamp"] = str(ts)
            payload["sign"] = _compute_sign(self.secret, ts)
        return payload

    async def _send_card(self, webhook_url: str, card: dict[str, Any]) -> bool:
        """向单个 Webhook 发送卡片,内部走速率限制 + 重试。"""
        await self._rate_limiter.acquire()
        payload = self._build_payload(card)
        client = await self._get_client()
        try:
            await self._post_webhook(client, webhook_url, payload)
            return True
        except Exception as e:
            logger.error(
                "feishu_send_failed",
                webhook_url=_redact_webhook(webhook_url),
                error=str(e),
            )
            return False

    async def send(self, content: Content) -> bool:
        """发送单条 Content 到所有配置的 Webhook。

        任一 Webhook 失败不影响其他 Webhook;只有当全部失败时才返回 ``False``。
        永不抛异常(失败已记录日志),让 pipeline 继续运行。
        """
        if not self.webhook_urls:
            logger.error("feishu_no_webhook_urls")
            return False

        card = self._format_card(content)
        results: list[bool] = []
        for idx, url in enumerate(self.webhook_urls):
            ok = await self._send_card(url, card)
            results.append(ok)
            if not ok:
                logger.warning(
                    "feishu_partial_failure",
                    webhook_url=_redact_webhook(url),
                    content_id=content.id,
                )
            # 多 Webhook 之间强制 200ms 间隔(限流 5 req/秒)
            if idx < len(self.webhook_urls) - 1 and self.interval_seconds > 0:
                await asyncio.sleep(self.interval_seconds)

        success = all(results)
        if success:
            logger.info(
                "feishu_sent",
                content_id=content.id,
                title=content.title,
                webhook_count=len(self.webhook_urls),
            )
        return success

    async def test_send(self) -> bool:
        """向所有 Webhook 发送测试消息(供 CLI ``test-notify`` 调用)。"""
        if not self.webhook_urls:
            logger.error("feishu_no_webhook_urls")
            return False
        card = self._format_test_message()
        results: list[bool] = []
        for idx, url in enumerate(self.webhook_urls):
            ok = await self._send_card(url, card)
            results.append(ok)
            if idx < len(self.webhook_urls) - 1 and self.interval_seconds > 0:
                await asyncio.sleep(self.interval_seconds)
        return all(results)


# ============================================================
# Helpers
# ============================================================


def _safe_inline(text: str) -> str:
    """lark_md inline 文本:把换行归一为空格,避免破坏卡片结构。

    lark_md 允许 ``\n`` 换行但 inline 字段最好保持单行。
    """
    if text is None:
        return ""
    return str(text).replace("\r", " ").replace("\n", " ")


def _redact_webhook(url: str) -> str:
    """对 Webhook URL 脱敏(隐藏 token 部分),日志里不暴露完整 token。"""
    if not url:
        return ""
    # 形如 https://open.feishu.cn/open-apis/bot/v2/hook/<token>
    parts = url.split("/hook/", 1)
    if len(parts) == 2 and parts[1]:
        token = parts[1]
        masked = token[:4] + "***" + token[-4:] if len(token) > 8 else "***"
        return f"{parts[0]}/hook/{masked}"
    return url


__all__ = [
    "FeishuNotifier",
    "_compute_sign",
    "_parse_webhook_urls",
    "_parse_retry_after",
]
