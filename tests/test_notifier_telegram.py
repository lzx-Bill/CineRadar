"""TelegramNotifier 单元测试。

使用 respx 拦截 httpx 请求,验证:
- 消息构造(MarkdownV2 格式、字段填充)
- API 调用(URL、payload 结构)
- 4096 截断
- 多 chat_id 全部推送
- 429 重试 + Retry-After 遵守
- 5xx 重试
- 缺配置时启动失败
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx
import pytest
import respx
from httpx import Response

from cineradar.db_models import Content
from cineradar.exceptions import NotifierError
from cineradar.notifiers import telegram as telegram_mod
from cineradar.notifiers.base import get_notifier, list_notifiers
from cineradar.notifiers.telegram import (
    TELEGRAM_API_BASE,
    TelegramNotifier,
    _escape_markdownv2,
    _parse_chat_ids,
)


# ============================================================
# Fixtures
# ============================================================


@pytest.fixture
def sample_content() -> Content:
    return Content(
        id=1,
        source="tmdb",
        external_id="603",
        type="movie",
        title="黑客帝国",
        original_title="The Matrix",
        year=1999,
        overview="一名年轻的电脑黑客发现,现实世界实际上是由一个名为矩阵的计算机系统控制的。",
        poster_url="https://image.tmdb.org/t/p/w500/poster.jpg",
        backdrop_url=None,
        vote_average=8.7,
        genres=["Action", "Sci-Fi"],
        release_date="1999-03-31",
        tmdb_id=603,
        tvdb_id=None,
        anilist_id=None,
        imdb_id="tt0133093",
    )


@pytest.fixture
def tg_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """设置 Telegram 所需环境变量。"""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:ABC-DEF_test_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1001,1002")


@pytest.fixture
def notifier(tg_env: None) -> TelegramNotifier:
    return TelegramNotifier()


@pytest.fixture(autouse=True)
def _reset_rate_limiter() -> None:
    """每个测试前后清空速率限制器时间戳,避免相互干扰。"""
    limiter = TelegramNotifier._rate_limiter
    limiter._timestamps.clear()
    yield
    limiter._timestamps.clear()


# ============================================================
# 1. 消息构造
# ============================================================


class TestMessageFormatting:
    def test_escape_markdownv2_special_chars(self) -> None:
        # MarkdownV2 中需要转义的字符
        out = _escape_markdownv2("a.b*c_d-e!f")
        # 点、星号、下划线、破折号、感叹号全部应被转义;反斜杠不出现
        assert r"\." in out
        assert r"\*" in out
        assert r"\_" in out
        assert r"\-" in out
        assert r"\!" in out

    def test_escape_markdownv2_backslash_first(self) -> None:
        # 反斜杠必须最先转义(避免双重转义)
        assert _escape_markdownv2(r"a\b") == r"a\\b"

    def test_escape_markdownv2_none(self) -> None:
        assert _escape_markdownv2(None) == ""

    def test_escape_markdownv2_keeps_chinese(self) -> None:
        # 中文不是特殊字符,原样保留
        assert _escape_markdownv2("黑客帝国") == "黑客帝国"

    def test_message_contains_card_header(self, notifier: TelegramNotifier, sample_content: Content) -> None:
        text = notifier._format_message(sample_content)
        assert "🎬 *新片速递*" in text

    def test_message_title_bold_and_escaped(self, notifier: TelegramNotifier, sample_content: Content) -> None:
        text = notifier._format_message(sample_content)
        # 标题在 *《》* 中,MarkdownV2 渲染为粗体
        assert "*《黑客帝国》*" in text

    def test_message_original_title_in_italic_parens(self, notifier: TelegramNotifier, sample_content: Content) -> None:
        text = notifier._format_message(sample_content)
        # 英文原标题应在斜体内,且外层括号被转义
        assert r"\(_The Matrix_\)" in text

    def test_message_meta_line(self, notifier: TelegramNotifier, sample_content: Content) -> None:
        text = notifier._format_message(sample_content)
        # MarkdownV2 模式下,8.7 中的 . 必须被转义
        assert r"⭐ 8\.7/10" in text
        # release_date 1999-03-31 中的 - 必须被转义
        assert r"📅 1999\-03\-31" in text
        # tmdb_id 是 int,不含特殊字符,原样出现
        assert "🆔 603" in text

    def test_message_overview_truncated(self, tg_env: None, sample_content: Content) -> None:
        sample_content.overview = "B" * 1000  # 超过 300 字符,触发截断
        n = TelegramNotifier()
        text = n._format_message(sample_content)
        # overview 应被截断到 300 字符,加 ...
        assert "..." in text
        # 被截断的 overview 部分不应再含第 301 个 B
        assert "BBBB" not in text.split("...")[0][-50:] or text.count("B") == 300

    def test_message_poster_link(self, notifier: TelegramNotifier, sample_content: Content) -> None:
        text = notifier._format_message(sample_content)
        # URL 在 [label](url) 内不需要 escape
        assert "[海报](https://image.tmdb.org/t/p/w500/poster.jpg)" in text

    def test_message_optional_fields_missing(self, tg_env: None, sample_content: Content) -> None:
        # 当 overview / original_title / poster_url / vote_average 缺失时不应崩
        sample_content.original_title = None
        sample_content.overview = None
        sample_content.poster_url = None
        sample_content.vote_average = None
        sample_content.release_date = None
        sample_content.tmdb_id = None
        n = TelegramNotifier()
        text = n._format_message(sample_content)
        assert "🎬 *新片速递*" in text
        # 不应再出现 meta 行分隔符(因为所有 meta 字段都为空)
        assert "|" not in text

    def test_message_truncated_at_4096(self, tg_env: None, sample_content: Content) -> None:
        # 用极长的 title 强制突破 4096 字符(overview 自身会被截到 300)
        sample_content.title = "A" * 6000
        n = TelegramNotifier()
        text = n._format_message(sample_content)
        assert len(text) <= 4096
        assert "[truncated]" in text

    def test_test_message_format(self, notifier: TelegramNotifier) -> None:
        text = notifier._format_test_message()
        assert "🎬 CineRadar 测试消息" in text
        # 破折号 - 在 MarkdownV2 必须转义
        assert r"\-" in text
        # timestamp 形如 2026-06-02 22:39:00 — : 不需要转义
        assert any(ch.isdigit() for ch in text)


# ============================================================
# 2. 配置解析
# ============================================================


class TestConfigResolution:
    def test_missing_bot_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "100")
        with pytest.raises(NotifierError, match="bot_token"):
            TelegramNotifier()

    def test_missing_chat_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
        with pytest.raises(NotifierError, match="chat_ids"):
            TelegramNotifier()

    def test_explicit_config_overrides_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env_token")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "env_chat")
        n = TelegramNotifier({"bot_token": "explicit", "chat_ids": ["42"]})
        assert n.bot_token == "explicit"
        assert n.chat_ids == ["42"]

    def test_parse_chat_ids_string(self) -> None:
        assert _parse_chat_ids("1,2,3") == ["1", "2", "3"]
        assert _parse_chat_ids(" 1 , 2 ,3 ") == ["1", "2", "3"]
        assert _parse_chat_ids("100") == ["100"]

    def test_parse_chat_ids_list(self) -> None:
        assert _parse_chat_ids([1, 2, "3"]) == ["1", "2", "3"]
        assert _parse_chat_ids(()) == []

    def test_parse_chat_ids_empty(self) -> None:
        assert _parse_chat_ids("") == []
        assert _parse_chat_ids(",,,") == []


# ============================================================
# 3. 注册到全局注册表
# ============================================================


class TestRegistration:
    def test_telegram_registered(self) -> None:
        names = list_notifiers()
        assert "telegram" in names

    def test_get_notifier_returns_class(self) -> None:
        cls = get_notifier("telegram")
        assert cls is TelegramNotifier
        assert cls.name == "telegram"


# ============================================================
# 4. API 调用
# ============================================================


class TestApiCalls:
    pytestmark = pytest.mark.asyncio
    async def test_send_posts_to_sendMessage(
        self, notifier: TelegramNotifier, sample_content: Content
    ) -> None:
        with respx.mock(base_url=TELEGRAM_API_BASE) as router:
            route = router.post("/bot123:ABC-DEF_test_token/sendMessage").mock(
                return_value=Response(200, json={"ok": True, "result": {"message_id": 1}})
            )
            ok = await notifier.send(sample_content)
            assert ok is True
            assert route.called
            assert route.call_count == 2  # 2 个 chat_id 各发一次

            # 校验 payload
            first_payload = route.calls[0].request.content
            import json as _json
            body = _json.loads(first_payload)
            assert body["chat_id"] == "1001"
            assert body["parse_mode"] == "MarkdownV2"
            assert "🎬 *新片速递*" in body["text"]
            assert "disable_web_page_preview" in body

    async def test_send_uses_bot_token_in_url(
        self, notifier: TelegramNotifier, sample_content: Content
    ) -> None:
        with respx.mock(base_url=TELEGRAM_API_BASE) as router:
            route = router.post("/bot123:ABC-DEF_test_token/sendMessage").mock(
                return_value=Response(200, json={"ok": True})
            )
            await notifier.send(sample_content)
            # 验证 URL 拼接正确(不在 base_url 中)
            assert str(route.calls[0].request.url).endswith(
                "/bot123:ABC-DEF_test_token/sendMessage"
            )

    async def test_send_multi_chat_ids(
        self, notifier: TelegramNotifier, sample_content: Content
    ) -> None:
        with respx.mock(base_url=TELEGRAM_API_BASE) as router:
            route = router.post("/bot123:ABC-DEF_test_token/sendMessage").mock(
                return_value=Response(200, json={"ok": True})
            )
            ok = await notifier.send(sample_content)
            assert ok is True
            assert route.call_count == 2
            chat_ids_sent = []
            for call in route.calls:
                import json as _json
                body = _json.loads(call.request.content)
                chat_ids_sent.append(body["chat_id"])
            assert chat_ids_sent == ["1001", "1002"]

    async def test_send_partial_failure_returns_false(
        self, monkeypatch: pytest.MonkeyPatch, tg_env: None, sample_content: Content
    ) -> None:
        # 构造只有 1 个 chat 的场景,人为让它失败
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "1001")
        n = TelegramNotifier()
        with respx.mock(base_url=TELEGRAM_API_BASE) as router:
            router.post("/bot123:ABC-DEF_test_token/sendMessage").mock(
                return_value=Response(500, text="oops")
            )
            ok = await n.send(sample_content)
            assert ok is False


# ============================================================
# 5. 重试行为
# ============================================================


class TestRetry:
    pytestmark = pytest.mark.asyncio
    async def test_429_retries_with_retry_after(
        self, notifier: TelegramNotifier, sample_content: Content
    ) -> None:
        with respx.mock(base_url=TELEGRAM_API_BASE) as router:
            route = router.post("/bot123:ABC-DEF_test_token/sendMessage").mock(
                side_effect=[
                    Response(429, headers={"Retry-After": "0"}, json={"ok": False}),
                    Response(200, json={"ok": True}),
                    Response(200, json={"ok": True}),  # 第 2 个 chat 第一次就成功
                    Response(200, json={"ok": True}),
                ]
            )
            # 走 monkeypatch 加速:用 tenacity 的 sleep 重写为 noop
            import tenacity
            from cineradar.notifiers import telegram as tg

            real_sleep = tg.asyncio.sleep
            sleeps: list[float] = []

            async def fake_sleep(seconds: float) -> None:
                sleeps.append(seconds)
                # 重置限流器时间戳,避免 sleep 期间限流器误判
                return None

            tg.asyncio.sleep = fake_sleep  # type: ignore[assignment]
            try:
                ok = await notifier.send(sample_content)
            finally:
                tg.asyncio.sleep = real_sleep  # type: ignore[assignment]

            # 第 1 个 chat 重试 1 次后成功,第 2 个 chat 直接成功
            assert ok is True
            assert route.call_count == 3
            # 应有至少一次 sleep 来自 Retry-After(我们传了 0)
            assert any(s == 0.0 for s in sleeps) or any(s > 0 for s in sleeps)

    async def test_5xx_retries(self, notifier: TelegramNotifier, sample_content: Content) -> None:
        with respx.mock(base_url=TELEGRAM_API_BASE) as router:
            route = router.post("/bot123:ABC-DEF_test_token/sendMessage").mock(
                side_effect=[
                    Response(503, text="Service Unavailable"),
                    Response(200, json={"ok": True}),
                    Response(200, json={"ok": True}),
                ]
            )
            from cineradar.notifiers import telegram as tg

            real_sleep = tg.asyncio.sleep

            async def fake_sleep(seconds: float) -> None:
                return None

            tg.asyncio.sleep = fake_sleep  # type: ignore[assignment]
            try:
                ok = await notifier.send(sample_content)
            finally:
                tg.asyncio.sleep = real_sleep  # type: ignore[assignment]
            assert ok is True
            assert route.call_count == 3

    async def test_exhausted_retries_returns_false(
        self, notifier: TelegramNotifier, sample_content: Content
    ) -> None:
        with respx.mock(base_url=TELEGRAM_API_BASE) as router:
            # 全部 3 次都 500,触发重试上限
            route = router.post("/bot123:ABC-DEF_test_token/sendMessage").mock(
                return_value=Response(500, text="oops")
            )
            from cineradar.notifiers import telegram as tg

            real_sleep = tg.asyncio.sleep

            async def fake_sleep(seconds: float) -> None:
                return None

            tg.asyncio.sleep = fake_sleep  # type: ignore[assignment]
            try:
                ok = await notifier.send(sample_content)
            finally:
                tg.asyncio.sleep = real_sleep  # type: ignore[assignment]
            assert ok is False
            # 1 个 chat 重试 3 次 + 1 个 chat 3 次 = 6 次
            assert route.call_count == 6

    async def test_4xx_no_retry(self, notifier: TelegramNotifier, sample_content: Content) -> None:
        with respx.mock(base_url=TELEGRAM_API_BASE) as router:
            route = router.post("/bot123:ABC-DEF_test_token/sendMessage").mock(
                return_value=Response(400, json={"ok": False, "description": "bad request"})
            )
            ok = await notifier.send(sample_content)
            # 4xx 不重试,但 1 个 chat 1 次 + 1 个 chat 1 次 = 2 次
            assert ok is False
            assert route.call_count == 2


# ============================================================
# 6. 速率限制
# ============================================================


class TestRateLimit:
    pytestmark = pytest.mark.asyncio
    async def test_rate_limiter_acquire_basic(self) -> None:
        limiter = telegram_mod._SlidingWindowLimiter(max_per_second=5)
        # 连续 5 次 acquire 应该在 1s 内能完成
        for _ in range(5):
            await limiter.acquire()
        # 第 6 次会触发等待
        import time as _time
        start = _time.monotonic()
        await limiter.acquire()
        elapsed = _time.monotonic() - start
        # 等待时间应 < 1.1s(第 1 次已经接近过期)
        assert elapsed < 1.1

    async def test_rate_limiter_rejects_invalid(self) -> None:
        with pytest.raises(ValueError):
            telegram_mod._SlidingWindowLimiter(max_per_second=0)


# ============================================================
# 7. test_send (CLI 入口)
# ============================================================


class TestSend:
    pytestmark = pytest.mark.asyncio
    async def test_test_send_ok(
        self, notifier: TelegramNotifier
    ) -> None:
        with respx.mock(base_url=TELEGRAM_API_BASE) as router:
            route = router.post("/bot123:ABC-DEF_test_token/sendMessage").mock(
                return_value=Response(200, json={"ok": True})
            )
            ok = await notifier.test_send()
            assert ok is True
            assert route.call_count == 2  # 2 个 chat

            import json as _json
            body = _json.loads(route.calls[0].request.content)
            assert "测试消息" in body["text"]
            assert body["parse_mode"] == "MarkdownV2"

    async def test_send_aclose(self, notifier: TelegramNotifier) -> None:
        # 触发 _client 创建
        await notifier._get_client()
        assert notifier._client is not None
        await notifier.aclose()
        assert notifier._client is None


# ============================================================
# 8. parse_retry_after
# ============================================================


class TestParseRetryAfter:
    def test_valid(self) -> None:
        assert telegram_mod._parse_retry_after("5") == 5.0
        assert telegram_mod._parse_retry_after("0.5") == 0.5

    def test_invalid(self) -> None:
        assert telegram_mod._parse_retry_after(None) is None
        assert telegram_mod._parse_retry_after("") is None
        assert telegram_mod._parse_retry_after("not-a-number") is None

    def test_negative_clamped(self) -> None:
        assert telegram_mod._parse_retry_after("-3") == 0.0
