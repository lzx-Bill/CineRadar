"""FeishuNotifier 单元测试。

使用 respx 拦截 httpx 请求,验证:
- 交互式卡片构造(msg_type=interactive + header + elements)
- 签名校验(secret 模式开启/关闭)
- 重试(429 / 5xx)
- 缺配置时启动失败
- 多 Webhook(英文逗号分隔 / list)同步推送
- 速率限制器行为
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import pytest
import respx
from httpx import Response

from cineradar.db_models import Content
from cineradar.exceptions import NotifierError
from cineradar.notifiers import feishu as feishu_mod
from cineradar.notifiers.base import get_notifier, list_notifiers
from cineradar.notifiers.feishu import (
    CARD_HEADER_TITLE,
    FeishuNotifier,
    _compute_sign,
    _parse_retry_after,
    _parse_webhook_urls,
    _redact_webhook,
    _safe_inline,
)

WEBHOOK_URL_1 = "https://open.feishu.cn/open-apis/bot/v2/hook/aaaa_token_1111"
WEBHOOK_URL_2 = "https://open.feishu.cn/open-apis/bot/v2/hook/bbbb_token_2222"
SECRET = "test_secret_xyz"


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
def feishu_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """设置飞书所需环境变量(无 secret)。"""
    monkeypatch.setenv("FEISHU_WEBHOOK_URL", WEBHOOK_URL_1)


@pytest.fixture
def feishu_env_with_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """设置飞书所需环境变量(带 secret)。"""
    monkeypatch.setenv("FEISHU_WEBHOOK_URL", WEBHOOK_URL_1)
    monkeypatch.setenv("FEISHU_WEBHOOK_SECRET", SECRET)


@pytest.fixture
def notifier(feishu_env: None) -> FeishuNotifier:
    return FeishuNotifier()


@pytest.fixture
def notifier_with_secret(feishu_env_with_secret: None) -> FeishuNotifier:
    return FeishuNotifier()


@pytest.fixture(autouse=True)
def _reset_rate_limiter() -> None:
    """每个测试前后清空速率限制器时间戳,避免相互干扰。"""
    limiter = FeishuNotifier._rate_limiter
    limiter._timestamps.clear()
    yield
    limiter._timestamps.clear()


# ============================================================
# 1. 签名 / 配置解析辅助函数
# ============================================================


class TestSignHelpers:
    def test_compute_sign_matches_documented_algorithm(self) -> None:
        """对照飞书官方文档的签名算法,验证我们的实现。"""
        secret = "my_secret"
        timestamp = 1700000000
        # 飞书官方示例: timestamp\nsecret -> HMAC-SHA256 hex -> base64
        string_to_sign = f"{timestamp}\n{secret}"
        hmac_code = hmac.new(
            string_to_sign.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).hexdigest()
        expected = base64.b64encode(hmac_code.encode("utf-8")).decode("utf-8")
        assert _compute_sign(secret, timestamp) == expected

    def test_compute_sign_changes_with_timestamp(self) -> None:
        s1 = _compute_sign(SECRET, 1000)
        s2 = _compute_sign(SECRET, 2000)
        assert s1 != s2

    def test_compute_sign_changes_with_secret(self) -> None:
        s1 = _compute_sign("secret_a", 1000)
        s2 = _compute_sign("secret_b", 1000)
        assert s1 != s2

    def test_parse_webhook_urls_string(self) -> None:
        assert _parse_webhook_urls(WEBHOOK_URL_1) == [WEBHOOK_URL_1]

    def test_parse_webhook_urls_comma_separated(self) -> None:
        urls = f"{WEBHOOK_URL_1},{WEBHOOK_URL_2}"
        assert _parse_webhook_urls(urls) == [WEBHOOK_URL_1, WEBHOOK_URL_2]

    def test_parse_webhook_urls_list(self) -> None:
        assert _parse_webhook_urls([WEBHOOK_URL_1, WEBHOOK_URL_2]) == [
            WEBHOOK_URL_1,
            WEBHOOK_URL_2,
        ]

    def test_parse_webhook_urls_strips_whitespace(self) -> None:
        urls = f"  {WEBHOOK_URL_1} , {WEBHOOK_URL_2}  "
        assert _parse_webhook_urls(urls) == [WEBHOOK_URL_1, WEBHOOK_URL_2]

    def test_parse_webhook_urls_empty(self) -> None:
        assert _parse_webhook_urls("") == []
        assert _parse_webhook_urls(",,,") == []
        assert _parse_webhook_urls([]) == []

    def test_parse_retry_after_valid(self) -> None:
        assert _parse_retry_after("5") == 5.0
        assert _parse_retry_after("0.5") == 0.5

    def test_parse_retry_after_invalid(self) -> None:
        assert _parse_retry_after(None) is None
        assert _parse_retry_after("") is None
        assert _parse_retry_after("not-a-number") is None

    def test_parse_retry_after_negative_clamped(self) -> None:
        assert _parse_retry_after("-3") == 0.0

    def test_safe_inline_normalizes_newlines(self) -> None:
        assert _safe_inline("a\nb\rc") == "a b c"
        assert _safe_inline(None) == ""

    def test_redact_webhook_masks_token(self) -> None:
        out = _redact_webhook(WEBHOOK_URL_1)
        # token 部分应被脱敏
        assert "aaaa_token_1111" not in out
        # 路径前缀应保留
        assert "open.feishu.cn/open-apis/bot/v2/hook/" in out
        # 应有 mask 标记
        assert "***" in out

    def test_redact_webhook_short_token(self) -> None:
        # 太短的 token 也得安全处理(不能全显示)
        short = "https://open.feishu.cn/open-apis/bot/v2/hook/abc"
        out = _redact_webhook(short)
        assert "abc" not in out
        assert "***" in out

    def test_redact_webhook_no_hook(self) -> None:
        # 不含 /hook/ 的 URL 原样返回
        assert _redact_webhook("https://example.com/foo") == "https://example.com/foo"


# ============================================================
# 2. 配置解析
# ============================================================


class TestConfigResolution:
    def test_missing_webhook_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FEISHU_WEBHOOK_URL", raising=False)
        with pytest.raises(NotifierError, match="webhook"):
            FeishuNotifier()

    def test_empty_webhook_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", "")
        with pytest.raises(NotifierError, match="webhook"):
            FeishuNotifier()

    def test_explicit_config_overrides_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://env.example/hook/env")
        n = FeishuNotifier({"webhook_urls": ["https://explicit.example/hook/x"]})
        assert n.webhook_urls == ["https://explicit.example/hook/x"]

    def test_webhook_url_alias(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """单数 ``webhook_url`` 也能用。"""
        monkeypatch.delenv("FEISHU_WEBHOOK_URL", raising=False)
        n = FeishuNotifier({"webhook_url": WEBHOOK_URL_1})
        assert n.webhook_urls == [WEBHOOK_URL_1]

    def test_secret_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", WEBHOOK_URL_1)
        monkeypatch.setenv("FEISHU_WEBHOOK_SECRET", SECRET)
        n = FeishuNotifier()
        assert n.secret == SECRET

    def test_secret_empty_string_treated_as_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", WEBHOOK_URL_1)
        monkeypatch.setenv("FEISHU_WEBHOOK_SECRET", "   ")
        n = FeishuNotifier()
        assert n.secret is None

    def test_multi_webhook_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", f"{WEBHOOK_URL_1},{WEBHOOK_URL_2}")
        n = FeishuNotifier()
        assert n.webhook_urls == [WEBHOOK_URL_1, WEBHOOK_URL_2]


# ============================================================
# 3. 卡片消息构造
# ============================================================


class TestCardConstruction:
    def test_card_msg_type_is_interactive(
        self, notifier: FeishuNotifier, sample_content: Content
    ) -> None:
        card = notifier._format_card(sample_content)
        assert card["msg_type"] == "interactive"

    def test_card_header_title(self, notifier: FeishuNotifier, sample_content: Content) -> None:
        card = notifier._format_card(sample_content)
        header = card["card"]["header"]
        assert header["title"]["tag"] == "plain_text"
        assert header["title"]["content"] == CARD_HEADER_TITLE

    def test_card_has_title_field(self, notifier: FeishuNotifier, sample_content: Content) -> None:
        card = notifier._format_card(sample_content)
        elements = card["card"]["elements"]
        # 第一个 element 是字段 div
        first = elements[0]
        assert first["tag"] == "div"
        assert "fields" in first
        # 第一个 field 是 title,应该是 lark_md 加粗
        title_field = first["fields"][0]
        assert title_field["text"]["tag"] == "lark_md"
        assert "**" in title_field["text"]["content"]
        assert "黑客帝国" in title_field["text"]["content"]

    def test_card_meta_fields(self, notifier: FeishuNotifier, sample_content: Content) -> None:
        card = notifier._format_card(sample_content)
        fields = card["card"]["elements"][0]["fields"]
        # 提取所有 field 的 content
        contents = [f["text"]["content"] for f in fields]
        joined = " | ".join(contents)
        # 评分 / 上映日 / TMDB id
        assert "8.7" in joined
        assert "1999-03-31" in joined
        assert "603" in joined

    def test_card_overview_present(self, notifier: FeishuNotifier, sample_content: Content) -> None:
        card = notifier._format_card(sample_content)
        elements = card["card"]["elements"]
        # 应该有 div 包含 overview(lark_md)
        overview_divs = [e for e in elements if e.get("tag") == "div" and "text" in e]
        assert len(overview_divs) >= 1
        assert "电脑黑客" in overview_divs[0]["text"]["content"]

    def test_card_overview_truncated(self, feishu_env: None, sample_content: Content) -> None:
        sample_content.overview = "B" * 1000
        n = FeishuNotifier()
        card = n._format_card(sample_content)
        elements = card["card"]["elements"]
        overview_divs = [e for e in elements if e.get("tag") == "div" and "text" in e]
        text = overview_divs[0]["text"]["content"]
        assert text.endswith("...")
        # 应在 300 字符附近(300 B + "...")
        assert text.count("B") == 300

    def test_card_poster_button(self, notifier: FeishuNotifier, sample_content: Content) -> None:
        card = notifier._format_card(sample_content)
        elements = card["card"]["elements"]
        # 最后一个 element 应是 action / button
        action = [e for e in elements if e.get("tag") == "action"]
        assert len(action) == 1
        buttons = action[0]["actions"]
        assert len(buttons) == 1
        btn = buttons[0]
        assert btn["tag"] == "button"
        assert btn["type"] == "primary"
        assert btn["url"] == sample_content.poster_url
        assert btn["text"]["tag"] == "plain_text"

    def test_card_optional_fields_missing(self, feishu_env: None, sample_content: Content) -> None:
        # 全部清空,不应崩
        sample_content.original_title = None
        sample_content.overview = None
        sample_content.poster_url = None
        sample_content.vote_average = None
        sample_content.release_date = None
        sample_content.tmdb_id = None
        sample_content.year = None
        n = FeishuNotifier()
        card = n._format_card(sample_content)
        # 仍然要能生成有效卡片
        assert card["msg_type"] == "interactive"
        elements = card["card"]["elements"]
        # 字段 div 应当只剩 title 一项
        first = elements[0]
        # 至少 title
        assert any("黑客帝国" in f["text"]["content"] for f in first["fields"])
        # 不应有 action(button) 因为 poster_url 没了
        assert not any(e.get("tag") == "action" for e in elements)

    def test_test_card_format(self, notifier: FeishuNotifier) -> None:
        card = notifier._format_test_message()
        assert card["msg_type"] == "interactive"
        assert card["card"]["header"]["title"]["content"] == CARD_HEADER_TITLE
        # 找到 "测试消息" 字段
        fields = card["card"]["elements"][0]["fields"]
        joined = " ".join(f["text"]["content"] for f in fields)
        assert "CineRadar 测试消息" in joined
        # 应包含时间戳(任意数字)
        assert any(ch.isdigit() for ch in joined)


# ============================================================
# 4. 签名 / payload 包装
# ============================================================


class TestPayload:
    def test_payload_no_sign_without_secret(
        self, notifier: FeishuNotifier, sample_content: Content
    ) -> None:
        card = notifier._format_card(sample_content)
        payload = notifier._build_payload(card)
        assert "sign" not in payload
        assert "timestamp" not in payload

    def test_payload_includes_sign_with_secret(
        self, notifier_with_secret: FeishuNotifier, sample_content: Content
    ) -> None:
        card = notifier_with_secret._format_card(sample_content)
        payload = notifier_with_secret._build_payload(card)
        assert "sign" in payload
        assert "timestamp" in payload
        # timestamp 形如 1700000000 字符串
        ts = int(payload["timestamp"])
        # 在合理范围(2020~2100)
        assert 1577836800 < ts < 4102444800
        # sign 应当与独立计算的相同
        expected = _compute_sign(SECRET, ts)
        assert payload["sign"] == expected

    def test_payload_preserves_card_fields(
        self, notifier: FeishuNotifier, sample_content: Content
    ) -> None:
        card = notifier._format_card(sample_content)
        payload = notifier._build_payload(card)
        # card 内容应原样保留
        assert payload["msg_type"] == "interactive"
        assert payload["card"] == card["card"]


# ============================================================
# 5. 注册到全局注册表
# ============================================================


class TestRegistration:
    def test_feishu_registered(self) -> None:
        names = list_notifiers()
        assert "feishu" in names

    def test_get_notifier_returns_class(self) -> None:
        cls = get_notifier("feishu")
        assert cls is FeishuNotifier
        assert cls.name == "feishu"


# ============================================================
# 6. API 调用 / 发送
# ============================================================


class TestSend:
    pytestmark = pytest.mark.asyncio

    async def test_send_posts_to_webhook(
        self, notifier: FeishuNotifier, sample_content: Content
    ) -> None:
        with respx.mock() as router:
            route = router.post(WEBHOOK_URL_1).mock(
                return_value=Response(200, json={"StatusCode": 0, "msg": "success"})
            )
            ok = await notifier.send(sample_content)
            assert ok is True
            assert route.called
            assert route.call_count == 1

            body = json.loads(route.calls[0].request.content)
            assert body["msg_type"] == "interactive"
            assert "card" in body

    async def test_send_with_secret_includes_sign_in_body(
        self, notifier_with_secret: FeishuNotifier, sample_content: Content
    ) -> None:
        with respx.mock() as router:
            route = router.post(WEBHOOK_URL_1).mock(
                return_value=Response(200, json={"StatusCode": 0, "msg": "success"})
            )
            ok = await notifier_with_secret.send(sample_content)
            assert ok is True
            body = json.loads(route.calls[0].request.content)
            assert "sign" in body
            assert "timestamp" in body

    async def test_send_business_error_returns_false(
        self, notifier: FeishuNotifier, sample_content: Content
    ) -> None:
        # 飞书业务错误(StatusCode != 0)走 NotifierError → send 内部吞掉 → False
        with respx.mock() as router:
            router.post(WEBHOOK_URL_1).mock(
                return_value=Response(200, json={"StatusCode": 1, "msg": "param invalid"})
            )
            ok = await notifier.send(sample_content)
            assert ok is False

    async def test_send_invalid_json_returns_false(
        self, notifier: FeishuNotifier, sample_content: Content
    ) -> None:
        with respx.mock() as router:
            router.post(WEBHOOK_URL_1).mock(return_value=Response(200, text="not-json{"))
            ok = await notifier.send(sample_content)
            assert ok is False

    async def test_send_4xx_no_retry(
        self, notifier: FeishuNotifier, sample_content: Content
    ) -> None:
        with respx.mock() as router:
            route = router.post(WEBHOOK_URL_1).mock(return_value=Response(400, text="bad request"))
            ok = await notifier.send(sample_content)
            assert ok is False
            # 4xx 不重试
            assert route.call_count == 1


# ============================================================
# 7. 重试行为
# ============================================================


class TestRetry:
    pytestmark = pytest.mark.asyncio

    async def _patch_sleep(self) -> Any:
        """把 notifier 内部的 asyncio.sleep 替换成 no-op,加速测试。"""
        from cineradar.notifiers import feishu as fs

        real_sleep = fs.asyncio.sleep
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            return None

        fs.asyncio.sleep = fake_sleep  # type: ignore[assignment]
        return real_sleep, sleeps, fs

    async def test_429_retries_with_retry_after(
        self, notifier: FeishuNotifier, sample_content: Content
    ) -> None:
        real_sleep, sleeps, fs = await self._patch_sleep()
        try:
            with respx.mock() as router:
                route = router.post(WEBHOOK_URL_1).mock(
                    side_effect=[
                        Response(429, headers={"Retry-After": "0"}, json={"ok": False}),
                        Response(200, json={"StatusCode": 0, "msg": "ok"}),
                    ]
                )
                ok = await notifier.send(sample_content)
                assert ok is True
                # 第 1 次 429 重试,第 2 次成功
                assert route.call_count == 2
                # 至少有一次 sleep
                assert len(sleeps) >= 1
        finally:
            fs.asyncio.sleep = real_sleep  # type: ignore[assignment]

    async def test_5xx_retries(self, notifier: FeishuNotifier, sample_content: Content) -> None:
        real_sleep, _sleeps, fs = await self._patch_sleep()
        try:
            with respx.mock() as router:
                route = router.post(WEBHOOK_URL_1).mock(
                    side_effect=[
                        Response(503, text="Service Unavailable"),
                        Response(200, json={"StatusCode": 0, "msg": "ok"}),
                    ]
                )
                ok = await notifier.send(sample_content)
                assert ok is True
                assert route.call_count == 2
        finally:
            fs.asyncio.sleep = real_sleep  # type: ignore[assignment]

    async def test_exhausted_retries_returns_false(
        self, notifier: FeishuNotifier, sample_content: Content
    ) -> None:
        real_sleep, _sleeps, fs = await self._patch_sleep()
        try:
            with respx.mock() as router:
                route = router.post(WEBHOOK_URL_1).mock(return_value=Response(500, text="oops"))
                ok = await notifier.send(sample_content)
                assert ok is False
                # 3 次重试
                assert route.call_count == 3
        finally:
            fs.asyncio.sleep = real_sleep  # type: ignore[assignment]


# ============================================================
# 8. 多 Webhook 同步推送
# ============================================================


class TestMultiWebhook:
    pytestmark = pytest.mark.asyncio

    async def test_multi_webhook_send(
        self, monkeypatch: pytest.MonkeyPatch, sample_content: Content
    ) -> None:
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", f"{WEBHOOK_URL_1},{WEBHOOK_URL_2}")
        # 关掉强制 interval,让测试快
        n = FeishuNotifier({"interval_seconds": 0})
        with respx.mock() as router:
            r1 = router.post(WEBHOOK_URL_1).mock(return_value=Response(200, json={"StatusCode": 0}))
            r2 = router.post(WEBHOOK_URL_2).mock(return_value=Response(200, json={"StatusCode": 0}))
            ok = await n.send(sample_content)
            assert ok is True
            assert r1.called
            assert r2.called
            assert r1.call_count == 1
            assert r2.call_count == 1

    async def test_multi_webhook_partial_failure(
        self, monkeypatch: pytest.MonkeyPatch, sample_content: Content
    ) -> None:
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", f"{WEBHOOK_URL_1},{WEBHOOK_URL_2}")
        n = FeishuNotifier({"interval_seconds": 0})
        with respx.mock() as router:
            r1 = router.post(WEBHOOK_URL_1).mock(return_value=Response(200, json={"StatusCode": 0}))
            r2 = router.post(WEBHOOK_URL_2).mock(
                return_value=Response(200, json={"StatusCode": 1, "msg": "fail"})
            )
            ok = await n.send(sample_content)
            # 任一失败 → False
            assert ok is False
            assert r1.called
            assert r2.called

    async def test_send_no_webhook(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 测试防御:webhook_urls 为空(理论不会发生,_resolve_config 已拦)
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", WEBHOOK_URL_1)
        n = FeishuNotifier()
        n.webhook_urls = []  # 手动清空
        c = Content(id=1, source="tmdb", external_id="1", type="movie", title="x")
        ok = await n.send(c)
        assert ok is False


# ============================================================
# 9. test_send (CLI 入口)
# ============================================================


class TestCliTestSend:
    pytestmark = pytest.mark.asyncio

    async def test_test_send_ok(self, notifier: FeishuNotifier) -> None:
        with respx.mock() as router:
            route = router.post(WEBHOOK_URL_1).mock(
                return_value=Response(200, json={"StatusCode": 0, "msg": "ok"})
            )
            ok = await notifier.test_send()
            assert ok is True
            assert route.call_count == 1
            body = json.loads(route.calls[0].request.content)
            assert "测试消息" in body["card"]["elements"][0]["fields"][0]["text"]["content"]

    async def test_aclose(self, notifier: FeishuNotifier) -> None:
        # 触发 _client 创建
        await notifier._get_client()
        assert notifier._client is not None
        await notifier.aclose()
        assert notifier._client is None


# ============================================================
# 10. 速率限制器
# ============================================================


class TestRateLimit:
    pytestmark = pytest.mark.asyncio

    async def test_rate_limiter_acquire_basic(self) -> None:
        limiter = feishu_mod._SlidingWindowLimiter(max_per_second=5)
        # 5 次应在 1s 内能完成
        for _ in range(5):
            await limiter.acquire()
        # 第 6 次会触发等待
        start = time.monotonic()
        await limiter.acquire()
        elapsed = time.monotonic() - start
        # 等待时间应 < 1.1s
        assert elapsed < 1.1

    async def test_rate_limiter_rejects_invalid(self) -> None:
        with pytest.raises(ValueError):
            feishu_mod._SlidingWindowLimiter(max_per_second=0)
