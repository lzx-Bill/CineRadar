# -*- coding: utf-8 -*-  # noqa: UP009  -- 显式 UTF-8,Windows + 非 ASCII literal 必需
"""EmailNotifier 单元测试。

策略:
- 用 :class:`unittest.mock.AsyncMock` + ``patch`` 拦截 :mod:`aiosmtplib.SMTP` 的
  连接 / ``send_message`` 调用;不真发邮件,不依赖外部 SMTP 服务器。
- 校验:
  1. 配置解析(必填项缺失、邮箱格式、端口越界、STARTTLS/SSL 自动选择)
  2. 收件人解析(逗号分隔 + 去重 + strip)
  3. Subject 模板(``🎬 新片速递 - {title} ({year})``)
  4. HTML + 纯文本 multipart/alternative 内容
  5. HTML 转义(防 XSS / 模板注入)
  6. 原片链接(根据 content 上的跨源 ID 选 TMDB / IMDb / AniList)
  7. ``send()`` 调用 ``SMTP(...).send_message(...)`` 且参数正确
  8. 多个收件人都被传给底层 SMTP
  9. tenacity 重试 — 网络异常重试 3 次,SMTP 协议错误不重试
  10. 缺 / 错配置时构造失败(``NotifierError``)
  11. 全局注册表里包含 ``email``
  12. CLI test-notify 行为
"""

from __future__ import annotations

from email import message_from_bytes
from email.message import EmailMessage
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiosmtplib
import pytest

from cineradar.db_models import Content
from cineradar.exceptions import NotifierError
from cineradar.notifiers import email as email_mod
from cineradar.notifiers.base import get_notifier, list_notifiers
from cineradar.notifiers.email import (
    DEFAULT_RETRY_ATTEMPTS,
    DEFAULT_TIMEOUT_SECONDS,
    EmailNotifier,
    _build_html,
    _build_plain_text,
    _build_subject,
    _parse_recipients,
    _resolve_tls_mode,
    _source_link,
)

# ============================================================
# Fixtures
# ============================================================


@pytest.fixture
def sample_content() -> Content:
    """完整的 Content 样例(电影)。"""
    return Content(
        id=1,
        source="tmdb",
        external_id="603",
        type="movie",
        title="黑客帝国",
        original_title="The Matrix",
        year=1999,
        overview=(
            "一名年轻的电脑黑客发现,现实世界实际上是由一个名为矩阵的"
            "计算机系统控制的。<script>alert('xss')</script>"
        ),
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
def minimal_content() -> Content:
    """最小可用的 Content(只填必填字段)。"""
    return Content(
        id=2,
        source="tmdb",
        external_id="1",
        type="movie",
        title="Some Movie",
        year=2024,
        overview=None,
        poster_url=None,
        vote_average=None,
        release_date=None,
        tmdb_id=None,
    )


@pytest.fixture
def smtp_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """设置完整可用的 SMTP 环境变量。"""
    monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USERNAME", "user@gmail.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-password-123")
    monkeypatch.setenv("SMTP_FROM", "CineRadar <cineradar@gmail.com>")
    monkeypatch.setenv("SMTP_TO", "a@example.com, b@example.com")


@pytest.fixture
def notifier(smtp_env: None) -> EmailNotifier:
    return EmailNotifier()


# ============================================================
# 1. 配置解析
# ============================================================


class TestConfigResolution:
    def test_missing_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SMTP_HOST", raising=False)
        monkeypatch.setenv("SMTP_FROM", "x@y.com")
        monkeypatch.setenv("SMTP_TO", "a@b.com")
        with pytest.raises(NotifierError, match="SMTP_HOST"):
            EmailNotifier()

    def test_missing_from(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
        monkeypatch.delenv("SMTP_FROM", raising=False)
        monkeypatch.setenv("SMTP_TO", "a@b.com")
        with pytest.raises(NotifierError, match="SMTP_FROM"):
            EmailNotifier()

    def test_missing_to(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
        monkeypatch.setenv("SMTP_FROM", "x@y.com")
        monkeypatch.delenv("SMTP_TO", raising=False)
        with pytest.raises(NotifierError, match="SMTP_TO"):
            EmailNotifier()

    def test_invalid_port_not_int(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
        monkeypatch.setenv("SMTP_FROM", "x@y.com")
        monkeypatch.setenv("SMTP_TO", "a@b.com")
        monkeypatch.setenv("SMTP_PORT", "not-a-number")
        with pytest.raises(NotifierError, match="SMTP_PORT"):
            EmailNotifier()

    def test_invalid_port_out_of_range(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
        monkeypatch.setenv("SMTP_FROM", "x@y.com")
        monkeypatch.setenv("SMTP_TO", "a@b.com")
        monkeypatch.setenv("SMTP_PORT", "99999")
        with pytest.raises(NotifierError, match="SMTP_PORT"):
            EmailNotifier()

    def test_invalid_from_email(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
        monkeypatch.setenv("SMTP_FROM", "not-an-email")
        monkeypatch.setenv("SMTP_TO", "a@b.com")
        with pytest.raises(NotifierError, match="SMTP_FROM"):
            EmailNotifier()

    def test_invalid_to_email(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
        monkeypatch.setenv("SMTP_FROM", "x@y.com")
        monkeypatch.setenv("SMTP_TO", "a@b.com, not-an-email")
        with pytest.raises(NotifierError, match="SMTP_TO"):
            EmailNotifier()

    def test_explicit_config_overrides_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SMTP_HOST", "env-host")
        monkeypatch.setenv("SMTP_FROM", "env@y.com")
        monkeypatch.setenv("SMTP_TO", "env@a.com")
        n = EmailNotifier(
            {
                "host": "explicit.example.com",
                "port": 465,
                "username": "u",
                "password": "p",
                "from_addr": "explicit@y.com",
                "to_addrs": ["e1@a.com", "e2@a.com"],
            }
        )
        assert n.host == "explicit.example.com"
        assert n.port == 465
        assert n.username == "u"
        assert n.password == "p"
        assert n.from_addr == "explicit@y.com"
        assert n.to_addrs == ["e1@a.com", "e2@a.com"]
        # 465 -> SSL
        assert n.use_tls is True
        assert n.start_tls is False

    def test_explicit_config_partial_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """显式 config 只覆盖部分字段时,缺失字段回落 env。"""
        monkeypatch.setenv("SMTP_HOST", "env-host")
        monkeypatch.setenv("SMTP_FROM", "env@y.com")
        monkeypatch.setenv("SMTP_TO", "env@a.com")
        n = EmailNotifier({"host": "explicit.example.com"})
        assert n.host == "explicit.example.com"
        assert n.from_addr == "env@y.com"
        assert n.to_addrs == ["env@a.com"]

    def test_default_port_is_587(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
        monkeypatch.setenv("SMTP_FROM", "x@y.com")
        monkeypatch.setenv("SMTP_TO", "a@b.com")
        monkeypatch.delenv("SMTP_PORT", raising=False)
        n = EmailNotifier()
        assert n.port == 587
        assert n.use_tls is False
        assert n.start_tls is True


# ============================================================
# 2. TLS 自动选择
# ============================================================


class TestTlsAutoDetect:
    def test_port_465_uses_ssl(self) -> None:
        use_tls, start_tls = _resolve_tls_mode(465)
        assert use_tls is True
        assert start_tls is False

    def test_port_587_uses_starttls(self) -> None:
        use_tls, start_tls = _resolve_tls_mode(587)
        assert use_tls is False
        assert start_tls is True

    def test_port_25_plain(self) -> None:
        use_tls, start_tls = _resolve_tls_mode(25)
        assert use_tls is False
        assert start_tls is False

    def test_port_2525_plain(self) -> None:
        use_tls, start_tls = _resolve_tls_mode(2525)
        assert use_tls is False
        assert start_tls is False


# ============================================================
# 3. 收件人解析
# ============================================================


class TestParseRecipients:
    def test_comma_separated(self) -> None:
        assert _parse_recipients("a@x.com,b@x.com,c@x.com") == [
            "a@x.com",
            "b@x.com",
            "c@x.com",
        ]

    def test_strips_whitespace(self) -> None:
        assert _parse_recipients(" a@x.com , b@x.com ,c@x.com ") == [
            "a@x.com",
            "b@x.com",
            "c@x.com",
        ]

    def test_single(self) -> None:
        assert _parse_recipients("a@x.com") == ["a@x.com"]

    def test_empty_string(self) -> None:
        assert _parse_recipients("") == []
        assert _parse_recipients("   ") == []
        assert _parse_recipients(None) == []

    def test_only_commas(self) -> None:
        assert _parse_recipients(",,,") == []

    def test_dedup(self) -> None:
        assert _parse_recipients("a@x.com, b@x.com, a@x.com") == [
            "a@x.com",
            "b@x.com",
        ]

    def test_list_input(self) -> None:
        assert _parse_recipients(["a@x.com", "b@x.com"]) == ["a@x.com", "b@x.com"]

    def test_list_input_not_split(self) -> None:
        """list 输入的每一项视为单个收件人(不按逗号再拆)。

        实际场景:外部已经解析好的 list,直接 pass through。
        """
        assert _parse_recipients(["a@x.com", "b@x.com"]) == [
            "a@x.com",
            "b@x.com",
        ]
        # 包含逗号的整项会被原样保留(不会被错误拆分)
        assert _parse_recipients(["a@x.com", "b,c@x.com"]) == [
            "a@x.com",
            "b,c@x.com",
        ]


# ============================================================
# 4. Subject 模板
# ============================================================


class TestSubject:
    def test_subject_with_year(self, sample_content: Content) -> None:
        assert _build_subject(sample_content) == "🎬 新片速递 - 黑客帝国 (1999)"

    def test_subject_without_year(self, sample_content: Content) -> None:
        sample_content.year = None
        assert _build_subject(sample_content) == "🎬 新片速递 - 黑客帝国"

    def test_subject_empty_title(self) -> None:
        c = Content(
            id=1,
            source="tmdb",
            external_id="1",
            type="movie",
            title="",
            year=2024,
        )
        # 空 title 用占位
        assert "(无标题)" in _build_subject(c)

    def test_subject_includes_emoji(self, sample_content: Content) -> None:
        assert "🎬" in _build_subject(sample_content)


# ============================================================
# 5. 模板:纯文本 / HTML
# ============================================================


class TestPlainText:
    def test_contains_title(self, sample_content: Content) -> None:
        text = _build_plain_text(sample_content)
        assert "黑客帝国" in text

    def test_contains_year(self, sample_content: Content) -> None:
        text = _build_plain_text(sample_content)
        assert "(1999)" in text

    def test_contains_score(self, sample_content: Content) -> None:
        text = _build_plain_text(sample_content)
        assert "8.7/10" in text

    def test_contains_release_date(self, sample_content: Content) -> None:
        text = _build_plain_text(sample_content)
        assert "1999-03-31" in text

    def test_contains_type_label(self, sample_content: Content) -> None:
        text = _build_plain_text(sample_content)
        assert "电影" in text

    def test_contains_tmdb_id(self, sample_content: Content) -> None:
        text = _build_plain_text(sample_content)
        assert "TMDB ID: 603" in text

    def test_contains_imdb_id(self, sample_content: Content) -> None:
        text = _build_plain_text(sample_content)
        assert "tt0133093" in text

    def test_contains_poster_url(self, sample_content: Content) -> None:
        text = _build_plain_text(sample_content)
        assert "poster.jpg" in text

    def test_contains_source_link(self, sample_content: Content) -> None:
        text = _build_plain_text(sample_content)
        assert "themoviedb.org/movie/603" in text

    def test_minimal_content(self, minimal_content: Content) -> None:
        """最少的字段也能渲染(空字段自动省略)。"""
        text = _build_plain_text(minimal_content)
        assert "Some Movie" in text
        assert "(2024)" in text
        # 不应出现空字段
        assert "评分:" not in text
        assert "上映日期:" not in text
        assert "海报:" not in text


class TestHtml:
    def test_contains_title(self, sample_content: Content) -> None:
        html = _build_html(sample_content)
        assert "黑客帝国" in html

    def test_escapes_html_in_title(self) -> None:
        c = Content(
            id=1,
            source="tmdb",
            external_id="1",
            type="movie",
            title="<script>alert(1)</script>",
            year=2024,
        )
        html = _build_html(c)
        # 原始 <script> 不应出现,应被转义
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;" in html

    def test_escapes_overview_xss(self, sample_content: Content) -> None:
        # sample_content.overview 已经包含 <script>alert('xss')</script>
        html = _build_html(sample_content)
        # 原始 script 不应作为可执行标签出现
        assert "<script>alert('xss')</script>" not in html
        assert "&lt;script&gt;alert" in html

    def test_contains_poster_image(self, sample_content: Content) -> None:
        html = _build_html(sample_content)
        assert "<img" in html
        assert "poster.jpg" in html

    def test_no_poster_when_missing(self, minimal_content: Content) -> None:
        html = _build_html(minimal_content)
        assert "<img" not in html

    def test_contains_score_chip(self, sample_content: Content) -> None:
        html = _build_html(sample_content)
        assert "8.7" in html
        assert "8.7/10" in html or "8.7/10</span>" in html

    def test_contains_release_date_chip(self, sample_content: Content) -> None:
        html = _build_html(sample_content)
        assert "1999-03-31" in html

    def test_contains_type_chip(self, sample_content: Content) -> None:
        html = _build_html(sample_content)
        assert "电影" in html

    def test_contains_tmdb_id_chip(self, sample_content: Content) -> None:
        html = _build_html(sample_content)
        assert "TMDB #603" in html

    def test_contains_view_button(self, sample_content: Content) -> None:
        html = _build_html(sample_content)
        assert "查看原片" in html
        assert "themoviedb.org/movie/603" in html

    def test_contains_doctype(self, sample_content: Content) -> None:
        html = _build_html(sample_content)
        assert "<!DOCTYPE html>" in html

    def test_uses_table_layout(self, sample_content: Content) -> None:
        # Gmail/Outlook 兼容性:用 <table> 布局
        html = _build_html(sample_content)
        assert "<table" in html
        assert 'role="presentation"' in html

    def test_includes_meta_utf8(self, sample_content: Content) -> None:
        html = _build_html(sample_content)
        assert 'charset="utf-8"' in html

    def test_overview_truncated(self) -> None:
        c = Content(
            id=1,
            source="tmdb",
            external_id="1",
            type="movie",
            title="X",
            year=2024,
            overview="A" * 5000,
        )
        html = _build_html(c)
        # 5000 字符的 overview 应被截断
        assert "AAAA" in html
        assert html.count("A") < 5000  # 实际有截断


# ============================================================
# 6. 原片链接选择
# ============================================================


class TestSourceLink:
    def test_tmdb_movie(self, sample_content: Content) -> None:
        assert _source_link(sample_content) == "https://www.themoviedb.org/movie/603"

    def test_tmdb_tv(self) -> None:
        c = Content(
            id=1,
            source="tmdb",
            external_id="1",
            type="tv",
            title="X",
            year=2024,
            tmdb_id=999,
        )
        assert _source_link(c) == "https://www.themoviedb.org/tv/999"

    def test_imdb_only(self) -> None:
        c = Content(
            id=1,
            source="imdb",
            external_id="1",
            type="movie",
            title="X",
            year=2024,
            imdb_id="tt9999999",
        )
        assert _source_link(c) == "https://www.imdb.com/title/tt9999999/"

    def test_tvdb_only(self) -> None:
        c = Content(
            id=1,
            source="tvdb",
            external_id="1",
            type="tv",
            title="Breaking Bad",
            year=2008,
            tvdb_id=81189,
        )
        # 没有 slug,返回搜索页
        assert "thetvdb.com/search" in _source_link(c) or ""
        link = _source_link(c)
        assert link is not None
        assert "Breaking+Bad" in link

    def test_anilist_only(self) -> None:
        c = Content(
            id=1,
            source="anilist",
            external_id="1",
            type="anime",
            title="X",
            year=2024,
            anilist_id=21,
        )
        assert _source_link(c) == "https://anilist.co/anime/21"

    def test_no_ids(self) -> None:
        c = Content(
            id=1,
            source="manual",
            external_id="1",
            type="movie",
            title="X",
            year=2024,
        )
        assert _source_link(c) is None


# ============================================================
# 7. 邮件构造(EmailMessage)
# ============================================================


class TestMessageBuild:
    def test_subject_set(self, notifier: EmailNotifier, sample_content: Content) -> None:
        msg = notifier._build_message(sample_content)
        assert "🎬 新片速递 - 黑客帝国 (1999)" == msg["Subject"]

    def test_from_set(self, notifier: EmailNotifier, sample_content: Content) -> None:
        msg = notifier._build_message(sample_content)
        # RFC 5322: From 含 "CineRadar <cineradar@gmail.com>"
        assert "cineradar@gmail.com" in (msg["From"] or "")

    def test_to_set(self, notifier: EmailNotifier, sample_content: Content) -> None:
        msg = notifier._build_message(sample_content)
        to = msg["To"] or ""
        assert "a@example.com" in to
        assert "b@example.com" in to

    def test_date_set(self, notifier: EmailNotifier, sample_content: Content) -> None:
        msg = notifier._build_message(sample_content)
        assert msg["Date"] is not None

    def test_x_mailer(self, notifier: EmailNotifier, sample_content: Content) -> None:
        msg = notifier._build_message(sample_content)
        assert "CineRadar" in (msg["X-Mailer"] or "")

    def test_is_multipart(self, notifier: EmailNotifier, sample_content: Content) -> None:
        msg = notifier._build_message(sample_content)
        assert msg.is_multipart()
        # multipart/alternative
        types = [p.get_content_type() for p in msg.walk()]
        assert "text/plain" in types
        assert "text/html" in types

    def test_plain_text_first(self, notifier: EmailNotifier, sample_content: Content) -> None:
        """RFC 2046: multipart/alternative 中最后一个 part 是 preferred。"""
        msg = notifier._build_message(sample_content)
        parts = list(msg.walk())
        # text/html 应该是最后一个(客户端优先用)
        plain_idx = next(
            i for i, p in enumerate(parts) if p.get_content_type() == "text/plain"
        )
        html_idx = next(
            i for i, p in enumerate(parts) if p.get_content_type() == "text/html"
        )
        assert plain_idx < html_idx

    def test_test_message(self, notifier: EmailNotifier) -> None:
        msg = notifier._build_test_message()
        assert "测试邮件" in (msg["Subject"] or "")
        assert msg.is_multipart()


# ============================================================
# 8. 实际发送 — mock aiosmtplib.SMTP
# ============================================================


class TestSend:
    @pytest.mark.asyncio
    async def test_send_success(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        """正常路径:SMTP() 上下文管理器 + send_message。"""
        smtp_instance = MagicMock()
        smtp_instance.send_message = AsyncMock(
            return_value=({recipient: MagicMock() for recipient in notifier.to_addrs}, "ok")
        )
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance) as smtp_cls:
            ok = await notifier.send(sample_content)
            assert ok is True
            smtp_cls.assert_called_once()
            kwargs = smtp_cls.call_args.kwargs
            # 587 -> start_tls=True, use_tls=False
            assert kwargs["hostname"] == "smtp.gmail.com"
            assert kwargs["port"] == 587
            assert kwargs["use_tls"] is False
            assert kwargs["start_tls"] is True
            assert kwargs["username"] == "user@gmail.com"
            assert kwargs["password"] == "app-password-123"
            # send_message 被调用,recipients 是所有收件人
            smtp_instance.send_message.assert_called_once()
            call_kwargs = smtp_instance.send_message.call_args.kwargs
            assert call_kwargs["recipients"] == notifier.to_addrs

    @pytest.mark.asyncio
    async def test_send_uses_ssl_for_465(
        self, monkeypatch: pytest.MonkeyPatch, sample_content: Content
    ) -> None:
        """465 端口 → use_tls=True(SSL 一次握手)。"""
        monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
        monkeypatch.setenv("SMTP_PORT", "465")
        monkeypatch.setenv("SMTP_USERNAME", "u")
        monkeypatch.setenv("SMTP_PASSWORD", "p")
        monkeypatch.setenv("SMTP_FROM", "x@y.com")
        monkeypatch.setenv("SMTP_TO", "a@b.com")
        n = EmailNotifier()
        assert n.use_tls is True
        assert n.start_tls is False

        smtp_instance = MagicMock()
        smtp_instance.send_message = AsyncMock(
            return_value=({"a@b.com": MagicMock()}, "ok")
        )
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(
            email_mod.aiosmtplib, "SMTP", return_value=smtp_instance
        ) as smtp_cls:
            ok = await n.send(sample_content)
            assert ok is True
            kwargs = smtp_cls.call_args.kwargs
            assert kwargs["use_tls"] is True
            assert kwargs["start_tls"] is False

    @pytest.mark.asyncio
    async def test_send_retries_on_network_error(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        """网络异常 → tenacity 重试 3 次。"""
        attempt_count = 0

        async def flaky_send_message(*args: Any, **kwargs: Any) -> Any:
            nonlocal attempt_count
            attempt_count += 1
            raise ConnectionError("network unreachable")

        smtp_instance = MagicMock()
        smtp_instance.send_message = flaky_send_message
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            ok = await notifier.send(sample_content)
            assert ok is False
            # 默认 3 次重试
            assert attempt_count == DEFAULT_RETRY_ATTEMPTS

    @pytest.mark.asyncio
    async def test_send_retries_then_succeeds(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        """前 N-1 次失败,最后一次成功 → 返回 True,只重试剩余次数。"""
        attempt_count = 0

        async def flaky_send_message(*args: Any, **kwargs: Any) -> Any:
            nonlocal attempt_count
            attempt_count += 1
            if attempt_count < 2:
                raise ConnectionError("transient")
            return ({r: MagicMock() for r in notifier.to_addrs}, "ok")

        smtp_instance = MagicMock()
        smtp_instance.send_message = flaky_send_message
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            ok = await notifier.send(sample_content)
            assert ok is True
            assert attempt_count == 2  # 第 1 次失败,第 2 次成功

    @pytest.mark.asyncio
    async def test_send_smtp_response_error_no_retry(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        """SMTPResponseException(认证/命令错误)不重试,直接 False。

        ``aiosmtplib.SMTPResponseException`` 在 5.x 是 ``(code, message, /)``
        **positional-only** 构造器;用 keyword args 反而会抛 TypeError,
        TypeError 不在重试白名单里 → 凑巧 attempts=1,测试等于没测目标行。
        所以这里必须用 positional args,让真正的 SMTPResponseException 飞出来,
        才能验证"它**没**被重试"。

        还要同时验证:如果父类 SMTPException 进了白名单(原 bug),该异常
        也会因 isinstance 命中而被重试 → attempts=3。所以这个测试也是
        父类匹配 bug 的回归测试。
        """
        attempt_count = 0

        async def auth_fail(*args: Any, **kwargs: Any) -> Any:
            nonlocal attempt_count
            attempt_count += 1
            # 535 = Authentication credentials invalid
            # ⚠️ 必须是 positional args(code, message, /),keyword 会 TypeError
            raise aiosmtplib.SMTPResponseException(
                535, b"Authentication credentials invalid"
            )

        smtp_instance = MagicMock()
        smtp_instance.send_message = auth_fail
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            ok = await notifier.send(sample_content)
            assert ok is False
            # 不重试:SMTPResponseException 是 SMTPException 子类,
            # retry 谓词必须显式排除它,否则 attempts=3
            assert attempt_count == 1, (
                f"SMTPResponseException 不应被重试,但实际 attempts={attempt_count}"
            )

    @pytest.mark.asyncio
    async def test_send_timeout_retries(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        """TimeoutError 也是可重试异常。"""
        attempt_count = 0

        async def timeout_send(*args: Any, **kwargs: Any) -> Any:
            nonlocal attempt_count
            attempt_count += 1
            raise TimeoutError("connect timeout")

        smtp_instance = MagicMock()
        smtp_instance.send_message = timeout_send
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            ok = await notifier.send(sample_content)
            assert ok is False
            assert attempt_count == DEFAULT_RETRY_ATTEMPTS

    @pytest.mark.asyncio
    async def test_send_smtp_server_disconnected_retries(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        """SMTPServerDisconnected(SMTPException 子类但**不是** ResponseException)
        是传输层瞬时问题,应该重试 3 次。

        这是 retry 谓词修复的回归测试 — 之前用 retry_if_exception_type(SMTPException)
        会把所有 SMTPException 子类一起重试,虽然 SMTPServerDisconnected 行为正确,
        但 SMTPResponseException(子类)也被错误重试。

        修复后:SMTPException 直接子类(transient) → 重试;
        SMTPResponseException 及其子类(认证/命令错误) → 不重试。
        """
        attempt_count = 0

        async def disconnect_send(*args: Any, **kwargs: Any) -> Any:
            nonlocal attempt_count
            attempt_count += 1
            raise aiosmtplib.SMTPServerDisconnected("server closed connection")

        smtp_instance = MagicMock()
        smtp_instance.send_message = disconnect_send
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            ok = await notifier.send(sample_content)
            assert ok is False
            # SMTPServerDisconnected 是 transient → 重试 3 次
            assert attempt_count == DEFAULT_RETRY_ATTEMPTS

    @pytest.mark.asyncio
    async def test_send_smtptimeout_retries(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        """SMTPTimeoutException(也是 SMTPException 直接子类)→ 重试 3 次。"""
        attempt_count = 0

        async def timeout_send(*args: Any, **kwargs: Any) -> Any:
            nonlocal attempt_count
            attempt_count += 1
            raise aiosmtplib.SMTPTimeoutError("read timeout")

        smtp_instance = MagicMock()
        smtp_instance.send_message = timeout_send
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            ok = await notifier.send(sample_content)
            assert ok is False
            assert attempt_count == DEFAULT_RETRY_ATTEMPTS

    @pytest.mark.asyncio
    async def test_send_recipient_refused_no_retry(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        """SMTPRecipientRefused(SMTPResponseException 子类)→ 不重试。

        550 5.1.1 'user unknown' 是永久性错误,重试 3 次也不会有不同结果。
        这是 retry 谓词修复的另一个回归测试。
        """
        attempt_count = 0

        async def refused_send(*args: Any, **kwargs: Any) -> Any:
            nonlocal attempt_count
            attempt_count += 1
            # SMTPRecipientRefused 是 SMTPResponseException 的子类
            raise aiosmtplib.SMTPRecipientRefused(
                "user@example.com", 550, b"5.1.1 User unknown"
            )

        smtp_instance = MagicMock()
        smtp_instance.send_message = refused_send
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            ok = await notifier.send(sample_content)
            assert ok is False
            # SMTPRecipientRefused → 不重试
            assert attempt_count == 1, (
                f"SMTPRecipientRefused 不应被重试,但实际 attempts={attempt_count}"
            )

    @pytest.mark.asyncio
    async def test_send_no_title_returns_false(
        self,
        notifier: EmailNotifier,
    ) -> None:
        """title 为空时直接返回 False(不连 SMTP)。"""
        c = Content(
            id=1,
            source="tmdb",
            external_id="1",
            type="movie",
            title="",
            year=2024,
        )
        with patch.object(email_mod.aiosmtplib, "SMTP") as smtp_cls:
            ok = await notifier.send(c)
            assert ok is False
            smtp_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_no_recipients_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """to_addrs 为空时直接返回 False。"""
        monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
        monkeypatch.setenv("SMTP_FROM", "x@y.com")
        monkeypatch.setenv("SMTP_TO", "a@b.com")
        n = EmailNotifier()
        n.to_addrs = []  # 强制为空
        c = Content(
            id=1,
            source="tmdb",
            external_id="1",
            type="movie",
            title="X",
            year=2024,
        )
        ok = await n.send(c)
        assert ok is False

    @pytest.mark.asyncio
    async def test_send_passes_email_message(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        """校验传给 send_message 的第一个参数是 EmailMessage。"""
        smtp_instance = MagicMock()
        captured: list[EmailMessage] = []

        async def capture(msg: EmailMessage, *args: Any, **kwargs: Any) -> Any:
            captured.append(msg)
            return ({r: MagicMock() for r in notifier.to_addrs}, "ok")

        smtp_instance.send_message = capture
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            await notifier.send(sample_content)
        assert len(captured) == 1
        msg = captured[0]
        assert isinstance(msg, EmailMessage)
        assert msg["Subject"] is not None
        assert msg.is_multipart()

    @pytest.mark.asyncio
    async def test_send_multi_recipients(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        """多个收件人 → 都通过 recipients 参数传给 SMTP(底层会逐个 RCPT TO)。"""
        smtp_instance = MagicMock()
        smtp_instance.send_message = AsyncMock(
            return_value=({r: MagicMock() for r in notifier.to_addrs}, "ok")
        )
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            await notifier.send(sample_content)
            call_kwargs = smtp_instance.send_message.call_args.kwargs
            assert call_kwargs["recipients"] == [
                "a@example.com",
                "b@example.com",
            ]

    @pytest.mark.asyncio
    async def test_send_uses_default_timeout(
        self,
        notifier: EmailNotifier,
        sample_content: Content,
    ) -> None:
        smtp_instance = MagicMock()
        smtp_instance.send_message = AsyncMock(
            return_value=({r: MagicMock() for r in notifier.to_addrs}, "ok")
        )
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance) as smtp_cls:
            await notifier.send(sample_content)
            kwargs = smtp_cls.call_args.kwargs
            assert kwargs["timeout"] == DEFAULT_TIMEOUT_SECONDS


# ============================================================
# 9. test_send (CLI test-notify 用)
# ============================================================


class TestTestSend:
    @pytest.mark.asyncio
    async def test_test_send_success(self, notifier: EmailNotifier) -> None:
        smtp_instance = MagicMock()
        smtp_instance.send_message = AsyncMock(
            return_value=({r: MagicMock() for r in notifier.to_addrs}, "ok")
        )
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            ok = await notifier.test_send()
            assert ok is True

    @pytest.mark.asyncio
    async def test_test_send_failure(self, notifier: EmailNotifier) -> None:
        smtp_instance = MagicMock()
        smtp_instance.send_message = AsyncMock(
            side_effect=ConnectionError("refused")
        )
        smtp_instance.__aenter__ = AsyncMock(return_value=smtp_instance)
        smtp_instance.__aexit__ = AsyncMock(return_value=None)

        with patch.object(email_mod.aiosmtplib, "SMTP", return_value=smtp_instance):
            ok = await notifier.test_send()
            assert ok is False

    @pytest.mark.asyncio
    async def test_test_send_no_recipients(self, smtp_env: None) -> None:
        n = EmailNotifier()
        n.to_addrs = []
        ok = await n.test_send()
        assert ok is False


# ============================================================
# 10. 全局注册表
# ============================================================


class TestRegistration:
    def test_email_registered(self) -> None:
        assert "email" in list_notifiers()

    def test_get_notifier_returns_class(self) -> None:
        cls = get_notifier("email")
        assert cls is EmailNotifier
        assert cls.name == "email"


# ============================================================
# 11. aclose
# ============================================================


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_aclose_noop(self, notifier: EmailNotifier) -> None:
        # 不应抛异常
        await notifier.aclose()
        # 再调一次也不应抛
        await notifier.aclose()


# ============================================================
# 12. 边界场景
# ============================================================


class TestEdgeCases:
    def test_overview_with_html_in_subject(
        self, notifier: EmailNotifier
    ) -> None:
        """Subject 中的特殊字符不需要 HTML 转义(因为是 header)。"""
        c = Content(
            id=1,
            source="tmdb",
            external_id="1",
            type="movie",
            title="Tom & Jerry",
            year=2024,
        )
        msg = notifier._build_message(c)
        # subject 中的 & 不会破坏 MIME 解析(EmailMessage 自动 encode)
        # 重要的是 msg.is_multipart() 仍成立
        assert msg.is_multipart()

    def test_year_zero_in_subject(self) -> None:
        c = Content(
            id=1,
            source="tmdb",
            external_id="1",
            type="movie",
            title="X",
            year=0,  # pythonic falsy
        )
        subject = _build_subject(c)
        # 0 是合法年份,不应被当作 None
        assert "(0)" in subject

    def test_minimal_content_message_build(self, notifier: EmailNotifier) -> None:
        """最小字段也能正常构造邮件(空字段在模板里被省略)。"""
        c = Content(
            id=1,
            source="tmdb",
            external_id="1",
            type="movie",
            title="Minimal",
            year=2024,
        )
        msg = notifier._build_message(c)
        assert "Minimal" in (msg["Subject"] or "")
        assert msg.is_multipart()


# ============================================================
# 13. 邮件 raw bytes 解析(端到端验证 MIME 结构)
# ============================================================


class TestRawMessage:
    def test_raw_bytes_roundtrip(
        self, notifier: EmailNotifier, sample_content: Content
    ) -> None:
        """构造的 EmailMessage 序列化后能被 email parser 正确解析。"""
        from email.header import decode_header

        msg = notifier._build_message(sample_content)
        raw = msg.as_bytes()
        parsed = message_from_bytes(raw)
        # Subject 用 RFC 2047 编码(因为含非 ASCII),需要 decode_header
        subject_raw = parsed["Subject"] or ""
        decoded_parts = decode_header(subject_raw)
        subject = "".join(
            bytes(p[0]).decode(p[1] or "ascii") if isinstance(p[0], bytes) else p[0]
            for p in decoded_parts
        )
        assert "新片速递" in subject
        assert "黑客帝国" in subject
        assert "(1999)" in subject
        # multipart/alternative
        assert parsed.is_multipart()
        types = [p.get_content_type() for p in parsed.walk()]
        assert "text/plain" in types
        assert "text/html" in types
        # Content-Type 顶层是 multipart/alternative
        assert parsed.get_content_type() == "multipart/alternative"
