"""Telegram 通知渠道。

通过 Telegram Bot API 发送消息到配置的 chat_ids。使用
``httpx.AsyncClient`` 直接调用 API,避免引入 ``python-telegram-bot``
等重依赖。

主要能力:
- MarkdownV2 格式(默认)
- 多 chat_id 同步推送
- 超过 4096 字符自动截断
- 429 / 5xx 自动重试(指数退避,尊重 ``Retry-After``)
- 全局 25 msg/秒 速率限制(Telegram 上限 30/秒,留 5/秒余量)
"""

from __future__ import annotations

import asyncio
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

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_MESSAGE_LENGTH = 4096  # Telegram sendMessage 硬上限
DEFAULT_RATE_LIMIT_PER_SECOND = 25  # Telegram 公开上限 ~30/秒,留余量
DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_TIMEOUT_SECONDS = 10.0

# MarkdownV2 必须在实体外转义的字符。
# 参考:https://core.telegram.org/bots/api#markdownv2-style
_MARKDOWNV2_SPECIAL_CHARS = r"_*[]()~`>#+-=|{}.!"


# ============================================================
# Sliding-window rate limiter
# ============================================================


class _SlidingWindowLimiter:
    """简单的滑动窗口速率限制器,单进程内全局共享。

    在每秒钟窗口内最多允许 ``max_per_second`` 次 acquire(),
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
# MarkdownV2 escaping
# ============================================================


def _escape_markdownv2(text: str | None) -> str:
    """Escape MarkdownV2 特殊字符。

    在普通文本中,以下字符必须以反斜杠前缀转义:
    ``_ * [ ] ( ) ~ ` > # + - = | { } . !``
    """
    if text is None:
        return ""
    out = str(text)
    # 反斜杠必须最先转义,避免二次转义
    out = out.replace("\\", "\\\\")
    for ch in _MARKDOWNV2_SPECIAL_CHARS:
        out = out.replace(ch, f"\\{ch}")
    return out


def _parse_retry_after(value: str | None) -> float | None:
    """解析 ``Retry-After`` 头(秒数)。"""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


# ============================================================
# Telegram Notifier
# ============================================================


@register_notifier
class TelegramNotifier(NotifierBase):
    """Telegram Bot 通知渠道。

    配置来源(优先级从高到低):
    1. 构造时传入 ``config`` 字典(``bot_token`` / ``chat_ids`` / ``parse_mode``)
    2. 环境变量 ``TELEGRAM_BOT_TOKEN`` / ``TELEGRAM_CHAT_ID``

    ``TELEGRAM_CHAT_ID`` 支持用英文逗号分隔多个 chat id(个人、群组、频道均可)。
    """

    name: ClassVar[str] = "telegram"

    # 全局共享的速率限制器,避免多个 Notifier 实例各自计数
    _rate_limiter: ClassVar[_SlidingWindowLimiter] = _SlidingWindowLimiter(
        max_per_second=DEFAULT_RATE_LIMIT_PER_SECOND
    )

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        resolved = self._resolve_config(config)
        self.bot_token: str = resolved["bot_token"]
        self.chat_ids: list[str] = resolved["chat_ids"]
        self.parse_mode: str = resolved.get("parse_mode", "MarkdownV2")
        self.timeout: float = float(resolved.get("timeout", DEFAULT_TIMEOUT_SECONDS))
        self.api_base: str = resolved.get("api_base", TELEGRAM_API_BASE)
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
            bot_token = (
                config.get("bot_token")
                or config.get("botToken")
                or os.environ.get("TELEGRAM_BOT_TOKEN")
            )
            chat_ids_raw: Any = (
                config.get("chat_ids")
                or config.get("chat_id")
                or os.environ.get("TELEGRAM_CHAT_ID")
            )
            parse_mode = config.get("parse_mode") or "MarkdownV2"
            timeout = config.get("timeout", DEFAULT_TIMEOUT_SECONDS)
            api_base = config.get("api_base") or TELEGRAM_API_BASE
        else:
            bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
            chat_ids_raw = os.environ.get("TELEGRAM_CHAT_ID")
            parse_mode = "MarkdownV2"
            timeout = DEFAULT_TIMEOUT_SECONDS
            api_base = TELEGRAM_API_BASE

        if not bot_token:
            raise NotifierError(
                "Telegram bot_token 未配置:请设置 TELEGRAM_BOT_TOKEN 环境变量,"
                "或在初始化时通过 config 字典传入 bot_token"
            )
        if not chat_ids_raw:
            raise NotifierError(
                "Telegram chat_ids 未配置:请设置 TELEGRAM_CHAT_ID 环境变量"
                "(支持英文逗号分隔多个),或在初始化时传入"
            )

        chat_ids = _parse_chat_ids(chat_ids_raw)
        if not chat_ids:
            raise NotifierError("Telegram chat_ids 解析后为空")

        return {
            "bot_token": bot_token,
            "chat_ids": chat_ids,
            "parse_mode": parse_mode,
            "timeout": timeout,
            "api_base": api_base,
        }

    # ------------------------------------------------------------------
    # HTTP plumbing
    # ------------------------------------------------------------------

    def _api_url(self, method: str) -> str:
        return f"{self.api_base}/bot{self.bot_token}/{method}"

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
    async def _call_api(
        self,
        client: httpx.AsyncClient,
        method: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """单次 API 调用,内部被 tenacity 包裹以处理 429 / 5xx。"""
        url = self._api_url(method)
        resp = await client.post(url, json=payload)

        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
            logger.warning(
                "telegram_rate_limited",
                method=method,
                retry_after=retry_after,
            )
            raise _RetryableError(f"429 from {method}", retry_after=retry_after)

        if 500 <= resp.status_code < 600:
            logger.warning(
                "telegram_server_error",
                method=method,
                status=resp.status_code,
            )
            raise _RetryableError(f"{resp.status_code} from {method}")

        if resp.status_code >= 400:
            # 4xx 非 429 不重试:配置/参数问题,重试无用
            body = resp.text
            logger.error(
                "telegram_client_error",
                method=method,
                status=resp.status_code,
                body=body[:500],
            )
            raise httpx.HTTPStatusError(
                f"Telegram API error {resp.status_code}: {body[:200]}",
                request=resp.request,
                response=resp,
            )

        return cast(dict[str, Any], resp.json())

    # ------------------------------------------------------------------
    # Message formatting
    # ------------------------------------------------------------------

    def _format_message(self, content: Content) -> str:
        """构造 MarkdownV2 卡片消息。

        模板:
            🎬 *新片速递*

            *《{title}》* \\(_{original_title}_\\)
            ⭐ {vote_average}/10 | 📅 {release_date} | 🆔 {tmdb_id}

            {overview[:300]}...
            [海报]({poster_url})
        """
        lines: list[str] = ["🎬 *新片速递*", ""]

        title_esc = _escape_markdownv2(content.title)
        title_line = f"*《{title_esc}》*"
        if content.original_title:
            ot_esc = _escape_markdownv2(content.original_title)
            title_line += f" \\(_{ot_esc}_\\)"
        lines.append(title_line)

        meta_parts: list[str] = []
        if content.vote_average is not None:
            va = _escape_markdownv2(f"{content.vote_average:.1f}")
            meta_parts.append(f"⭐ {va}/10")
        if content.release_date:
            rd = _escape_markdownv2(content.release_date)
            meta_parts.append(f"📅 {rd}")
        if content.tmdb_id is not None:
            meta_parts.append(f"🆔 {content.tmdb_id}")
        if meta_parts:
            lines.append(" | ".join(meta_parts))
        lines.append("")

        if content.overview:
            raw_ov = content.overview or ""
            truncated = raw_ov[:300]
            suffix = "..." if len(raw_ov) > 300 else ""
            ov_esc = _escape_markdownv2(truncated)
            lines.append(f"{ov_esc}{suffix}")
            lines.append("")

        if content.poster_url:
            # Telegram 解析 [label](url) 时,url 内部不需要转义
            lines.append(f"[海报]({content.poster_url})")

        text = "\n".join(lines)

        # 兜底:超过 4096 字符则截断(预留 [truncated] 标记)
        if len(text) > MAX_MESSAGE_LENGTH:
            keep = MAX_MESSAGE_LENGTH - len("\n[truncated]")
            text = text[: max(0, keep)] + "\n[truncated]"
        return text

    def _format_test_message(self) -> str:
        """测试消息:``🎬 CineRadar 测试消息 - {timestamp}``。"""
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ts_esc = _escape_markdownv2(ts)
        return f"🎬 CineRadar 测试消息 \\- {ts_esc}"

    # ------------------------------------------------------------------
    # Public send API
    # ------------------------------------------------------------------

    async def _send_text(self, chat_id: str, text: str) -> bool:
        """向单个 chat 发送文本,内部走速率限制 + 重试。"""
        await self._rate_limiter.acquire()
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": self.parse_mode,
            "disable_web_page_preview": True,
        }
        client = await self._get_client()
        try:
            data = await self._call_api(client, "sendMessage", payload)
            return bool(data.get("ok"))
        except Exception as e:
            logger.error(
                "telegram_send_failed",
                chat_id=chat_id,
                error=str(e),
            )
            return False

    async def send(self, content: Content) -> bool:
        """发送单条 Content 到所有配置的 chat_ids。

        任一 chat 失败不影响其他 chat;只有当全部失败时才返回 ``False``。
        永不抛异常(失败已记录日志),让 pipeline 继续运行。
        """
        if not self.chat_ids:
            logger.error("telegram_no_chat_ids")
            return False

        text = self._format_message(content)
        results: list[bool] = []
        for chat_id in self.chat_ids:
            ok = await self._send_text(chat_id, text)
            results.append(ok)
            if not ok:
                logger.warning(
                    "telegram_partial_failure",
                    chat_id=chat_id,
                    content_id=content.id,
                )

        success = all(results)
        if success:
            logger.info(
                "telegram_sent",
                content_id=content.id,
                title=content.title,
                chat_count=len(self.chat_ids),
            )
        return success

    async def test_send(self) -> bool:
        """向所有 chat_ids 发送测试消息(供 CLI ``test-notify`` 调用)。"""
        if not self.chat_ids:
            logger.error("telegram_no_chat_ids")
            return False
        text = self._format_test_message()
        results: list[bool] = []
        for chat_id in self.chat_ids:
            ok = await self._send_text(chat_id, text)
            results.append(ok)
        return all(results)


def _parse_chat_ids(raw: Any) -> list[str]:
    """解析 ``TELEGRAM_CHAT_ID`` 为 list[str]。支持逗号分隔或已是列表。"""
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, (int, float)):
        return [str(int(raw))]
    s = str(raw).strip()
    if not s:
        return []
    # 优先按逗号分隔
    if "," in s:
        return [part.strip() for part in s.split(",") if part.strip()]
    return [s]


__all__ = ["TelegramNotifier"]
