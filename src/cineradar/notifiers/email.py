"""CineRadar 邮件(SMTP)通知渠道。

通过 :mod:`aiosmtplib` 异步发送 HTML + 纯文本 multipart 邮件到配置的收件人列表。
支持标准 SMTP / STARTTLS / SSL 三种模式,根据端口自动选择。

主要能力
--------
- **HTML 卡片 + 纯文本 fallback**(multipart/alternative)— 老式客户端也能看
- **多个收件人** — 英文逗号分隔,同时 To: 一份,RCPT TO 各自独立
- **TLS 自适应** —
  - ``465``(SMTPS)→ ``use_tls=True`` 一次性 SSL 握手
  - ``587``(submission)→ ``start_tls=True`` 走 STARTTLS
  - ``25``(明文)/``2525``(Alt)→ 明文 SMTP(部分企业内网常用)
- **tenacity 重试 3 次**,网络层异常(超时/连接失败)触发重试
- **失败返回 False**(不抛),由 :class:`ContentPipeline` 写入 ``content_notified``

配置来源
--------
从环境变量读取(``SMTP_HOST`` / ``SMTP_PORT`` / ``SMTP_USERNAME`` / ``SMTP_PASSWORD`` /
``SMTP_FROM`` / ``SMTP_TO``),也可以在构造时通过 ``config`` 字典显式传入(覆盖 env)。
"""

from __future__ import annotations

import os
import smtplib
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from html import escape
from typing import Any, ClassVar

import aiosmtplib
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from cineradar.db_models import Content
from cineradar.exceptions import NotifierError
from cineradar.logger import get_logger
from cineradar.notifiers.base import NotifierBase, register_notifier

_log = get_logger(__name__)


# ============================================================
# 常量
# ============================================================

#: 默认端口(STARTTLS submission)
DEFAULT_SMTP_PORT: int = 587

#: SSL/TLS 自动识别
SSL_PORT_DEFAULT: int = 465
STARTTLS_PORT_DEFAULT: int = 587

#: 重试
DEFAULT_RETRY_ATTEMPTS: int = 3

#: SMTP 操作超时(秒)
DEFAULT_TIMEOUT_SECONDS: float = 30.0

#: 一封邮件正文预览的简介最大长度
OVERVIEW_PREVIEW_CHARS: int = 600


# ============================================================
# 配置解析
# ============================================================


def _parse_recipients(raw: str | list[str] | None) -> list[str]:
    """把 ``SMTP_TO`` 字符串(逗号分隔)解析为 list[str]。

    接受 ``"a@x.com, b@x.com"`` / ``["a@x.com", "b@x.com"]`` / ``"a@x.com"``。
    自动 strip 空白;空字符串会被过滤;格式校验交由 SMTP 服务器。
    """
    if raw is None:
        return []
    items = list(raw) if isinstance(raw, (list, tuple, set)) else str(raw).split(",")
    out: list[str] = []
    for item in items:
        s = str(item).strip()
        if s:
            out.append(s)
    # 去重但保持顺序
    seen: set[str] = set()
    deduped: list[str] = []
    for x in out:
        if x not in seen:
            seen.add(x)
            deduped.append(x)
    return deduped


def _resolve_tls_mode(port: int) -> tuple[bool, bool]:
    """根据端口决定 ``(use_tls, start_tls)`` 组合。

    | 端口 | 行为                                |
    | ---- | ----------------------------------- |
    | 465  | ``use_tls=True``(SMTPS,一次性握手)  |
    | 587  | ``start_tls=True``(submission,推荐) |
    | 25/2525/其他 | 明文 SMTP(企业内网常见)    |
    """
    if port == SSL_PORT_DEFAULT:
        return True, False
    if port == STARTTLS_PORT_DEFAULT:
        return False, True
    return False, False


def _validate_email_addr(addr: str, field: str) -> str:
    """基础校验(必须有 ``@``,且两侧非空)。失败抛 NotifierError。"""
    name, email = parseaddr(addr)
    if not email or "@" not in email:
        raise NotifierError(
            f"SMTP {field} 格式不合法: {addr!r}(需形如 'name@example.com')"
        )
    return formataddr((name, email)) if name else email


# ============================================================
# 模板:HTML 卡片 + 纯文本
# ============================================================


def _build_subject(content: Content) -> str:
    """主题:``🎬 新片速递 - {title} ({year})``。"""
    title = (content.title or "(无标题)").strip()
    if content.year is not None:
        return f"🎬 新片速递 - {title} ({content.year})"
    return f"🎬 新片速递 - {title}"


def _build_plain_text(content: Content) -> str:
    """纯文本 fallback(老式客户端能看)。"""
    lines: list[str] = []
    title = content.title or "(无标题)"
    year = f" ({content.year})" if content.year else ""
    lines.append(f"🎬 新片速递 — {title}{year}")
    lines.append("=" * 40)
    lines.append("")

    meta: list[str] = []
    if content.vote_average is not None:
        meta.append(f"评分: {content.vote_average:.1f}/10")
    if content.release_date:
        meta.append(f"上映日期: {content.release_date}")
    if content.type:
        type_map = {"movie": "电影", "tv": "剧集", "anime": "动漫"}
        meta.append(f"类型: {type_map.get(content.type, content.type)}")
    if content.tmdb_id is not None:
        meta.append(f"TMDB ID: {content.tmdb_id}")
    if content.imdb_id:
        meta.append(f"IMDb: {content.imdb_id}")
    if meta:
        lines.append(" / ".join(meta))
        lines.append("")

    if content.overview:
        ov = content.overview.strip()
        if len(ov) > OVERVIEW_PREVIEW_CHARS:
            ov = ov[:OVERVIEW_PREVIEW_CHARS] + "..."
        lines.append("简介:")
        lines.append(ov)
        lines.append("")

    if content.poster_url:
        lines.append(f"海报: {content.poster_url}")
    lines.append("")

    # 链接到原片
    link = _source_link(content)
    if link:
        lines.append(f"查看原片: {link}")
    return "\n".join(lines)


def _source_link(content: Content) -> str | None:
    """根据 content 上的跨源 ID 生成"原片"链接。"""
    if content.tmdb_id is not None:
        kind = "tv" if content.type == "tv" else "movie"
        return f"https://www.themoviedb.org/{kind}/{content.tmdb_id}"
    if content.imdb_id:
        return f"https://www.imdb.com/title/{content.imdb_id}/"
    if content.tvdb_id is not None:
        # TVDB 详情页不直接暴露 ID,需要 slug;返回搜索页
        title_q = (content.title or "").replace(" ", "+")
        return f"https://thetvdb.com/search?query={title_q}"
    if content.anilist_id is not None:
        return f"https://anilist.co/anime/{content.anilist_id}"
    return None


def _build_html(content: Content) -> str:
    """HTML 卡片模板。

    设计目标:
    - 邮件客户端(Gmail / Outlook / QQ 邮箱)通用
    - 不依赖外链 CSS(部分客户端会剥外链);全部用 inline style
    - 海报缩略图右侧 + 文字左侧(海报可选)
    """
    title = escape(content.title or "(无标题)")
    year_html = (
        f'<span style="color:#9aa0a6;font-weight:400;margin-left:6px">'
        f"{escape(str(content.year))}</span>"
        if content.year
        else ""
    )

    # 元数据 chips
    chips: list[str] = []
    if content.vote_average is not None:
        chips.append(
            f'<span style="background:#fbbc04;color:#202124;'
            f'padding:2px 10px;border-radius:12px;margin-right:6px;'
            f'font-size:13px;font-weight:600">'
            f'⭐ {content.vote_average:.1f}/10</span>'
        )
    if content.release_date:
        chips.append(
            f'<span style="background:#e8eaed;color:#202124;'
            f'padding:2px 10px;border-radius:12px;margin-right:6px;'
            f'font-size:13px">'
            f"📅 {escape(content.release_date)}</span>"
        )
    type_map = {"movie": "🎞️ 电影", "tv": "📺 剧集", "anime": "🌸 动漫"}
    type_label = type_map.get(content.type, content.type or "未分类")
    chips.append(
        f'<span style="background:#e8eaed;color:#202124;'
        f'padding:2px 10px;border-radius:12px;margin-right:6px;'
        f'font-size:13px">'
        f"{type_label}</span>"
    )
    if content.tmdb_id is not None:
        chips.append(
            f'<span style="background:#e8eaed;color:#5f6368;'
            f'padding:2px 10px;border-radius:12px;margin-right:6px;'
            f'font-size:13px">'
            f"TMDB #{content.tmdb_id}</span>"
        )
    chips_html = "".join(chips)

    # 简介(HTML 转义;保留换行)
    overview_html = ""
    if content.overview:
        ov = content.overview.strip()
        if len(ov) > OVERVIEW_PREVIEW_CHARS:
            ov = ov[:OVERVIEW_PREVIEW_CHARS] + "..."
        # 简单换行处理
        ov_html = escape(ov).replace("\n", "<br>")
        overview_html = (
            '<div style="margin-top:14px;color:#3c4043;'
            'font-size:14px;line-height:1.55;'
            'white-space:normal;word-break:break-word">'
            f"{ov_html}"
            "</div>"
        )

    # 海报
    poster_html = ""
    if content.poster_url:
        poster_url_esc = escape(content.poster_url, quote=True)
        poster_html = (
            '<td width="140" valign="top" style="padding-right:18px">'
            f'<img src="{poster_url_esc}" alt="poster" '
            'width="140" style="display:block;border-radius:8px;'
            'border:1px solid #dadce0;max-width:140px"/>'
            "</td>"
        )

    # 查看原片按钮
    link = _source_link(content)
    button_html = ""
    if link:
        link_esc = escape(link, quote=True)
        button_html = (
            '<div style="margin-top:18px">'
            f'<a href="{link_esc}" target="_blank" '
            'style="display:inline-block;background:#1a73e8;'
            'color:#ffffff;padding:10px 22px;border-radius:6px;'
            'text-decoration:none;font-size:14px;font-weight:600;'
            'font-family:Arial,Helvetica,sans-serif">'
            "查看原片 →</a></div>"
        )

    # 海报 + 文字两栏
    cells = (
        f"{poster_html}"
        '<td valign="top" style="font-family:Arial,Helvetica,sans-serif">'
        f'<div style="font-size:20px;font-weight:700;color:#202124;'
        f'line-height:1.3">{title}{year_html}</div>'
        f'<div style="margin-top:10px">{chips_html}</div>'
        f"{overview_html}"
        f"{button_html}"
        "</td>"
    )

    # 整体页面(Gmail/Outlook 兼容 table 布局)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
</head>
<body style="margin:0;padding:0;background:#f6f8fa">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
         style="background:#f6f8fa;padding:24px 0">
    <tr>
      <td align="center">
        <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"
               style="background:#ffffff;border:1px solid #dadce0;
                      border-radius:10px;max-width:600px;width:100%">
          <tr>
            <td style="padding:6px 24px 0 24px">
              <div style="font-family:Arial,Helvetica,sans-serif;
                          font-size:12px;color:#1a73e8;font-weight:600;
                          letter-spacing:0.5px;padding-top:14px">
                🎬 CINE RADAR · 新片速递
              </div>
            </td>
          </tr>
          <tr>
            <td style="padding:12px 24px 22px 24px">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  {cells}
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:0 24px 16px 24px">
              <div style="border-top:1px solid #e8eaed;padding-top:12px;
                          color:#9aa0a6;font-size:11px;
                          font-family:Arial,Helvetica,sans-serif">
                由 CineRadar 自动推送 · 本邮件由 SMTP 渠道发送
              </div>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""


# ============================================================
# EmailNotifier
# ============================================================


@register_notifier
class EmailNotifier(NotifierBase):
    """SMTP 邮件通知渠道。

    配置来源(优先级从高到低):
    1. 构造时传入 ``config`` 字典(``host`` / ``port`` / ``username`` / ``password`` /
       ``from_addr`` / ``to_addrs``)
    2. 环境变量 ``SMTP_HOST`` / ``SMTP_PORT`` / ``SMTP_USERNAME`` /
       ``SMTP_PASSWORD`` / ``SMTP_FROM`` / ``SMTP_TO``

    多个收件人:``SMTP_TO`` 用英文逗号分隔(如 ``a@x.com,b@x.com``)。
    """

    name: ClassVar[str] = "email"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        resolved = self._resolve_config(config)
        self.host: str = resolved["host"]
        self.port: int = resolved["port"]
        self.username: str | None = resolved.get("username")
        self.password: str | None = resolved.get("password")
        self.from_addr: str = resolved["from_addr"]
        self.to_addrs: list[str] = resolved["to_addrs"]
        self.use_tls: bool = resolved["use_tls"]
        self.start_tls: bool = resolved["start_tls"]
        self.timeout: float = float(resolved.get("timeout", DEFAULT_TIMEOUT_SECONDS))

    # ------------------------------------------------------------------
    # 配置解析
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_config(config: Any) -> dict[str, Any]:
        """从 config dict / env 解析所有 SMTP 配置。

        抛出 :class:`NotifierError` 表示配置缺失(由 CLI 层捕获并提示)。
        """
        # 1) 归一化输入
        if isinstance(config, dict):
            host = config.get("host") or os.environ.get("SMTP_HOST")
            port_raw = config.get("port", os.environ.get("SMTP_PORT", DEFAULT_SMTP_PORT))
            username = config.get("username")
            if username is None:
                username = os.environ.get("SMTP_USERNAME")
            password = config.get("password")
            if password is None:
                password = os.environ.get("SMTP_PASSWORD")
            from_addr = config.get("from_addr") or os.environ.get("SMTP_FROM")
            to_raw = config.get("to_addrs")
            if to_raw is None:
                to_raw = os.environ.get("SMTP_TO")
            timeout = config.get("timeout", DEFAULT_TIMEOUT_SECONDS)
        else:
            host = os.environ.get("SMTP_HOST")
            port_raw = os.environ.get("SMTP_PORT", DEFAULT_SMTP_PORT)
            username = os.environ.get("SMTP_USERNAME")
            password = os.environ.get("SMTP_PASSWORD")
            from_addr = os.environ.get("SMTP_FROM")
            to_raw = os.environ.get("SMTP_TO")
            timeout = DEFAULT_TIMEOUT_SECONDS

        # 2) 必填项检查
        if not host:
            raise NotifierError(
                "SMTP_HOST 未配置:请在 .env 中设置 SMTP_HOST(例如 smtp.gmail.com)"
            )
        if not from_addr:
            raise NotifierError(
                "SMTP_FROM 未配置:请在 .env 中设置 SMTP_FROM(发件人邮箱)"
            )

        # 3) 端口整数转换
        try:
            port = int(port_raw)
        except (TypeError, ValueError) as e:
            raise NotifierError(
                f"SMTP_PORT 必须是整数,得到 {port_raw!r}: {e}"
            ) from e
        if not (1 <= port <= 65535):
            raise NotifierError(f"SMTP_PORT 越界(1-65535),得到 {port}")

        # 4) 收件人
        to_addrs = _parse_recipients(to_raw)
        if not to_addrs:
            raise NotifierError(
                "SMTP_TO 未配置或解析后为空:请在 .env 中设置 SMTP_TO"
                "(支持英文逗号分隔多个收件人)"
            )

        # 5) 校验邮箱格式
        from_addr_validated = _validate_email_addr(from_addr, "SMTP_FROM")
        for addr in to_addrs:
            _validate_email_addr(addr, "SMTP_TO")

        # 6) TLS 模式
        use_tls, start_tls = _resolve_tls_mode(port)

        return {
            "host": str(host).strip(),
            "port": port,
            "username": str(username).strip() if username else None,
            "password": str(password) if password else None,
            "from_addr": from_addr_validated,
            "to_addrs": to_addrs,
            "use_tls": use_tls,
            "start_tls": start_tls,
            "timeout": float(timeout),
        }

    # ------------------------------------------------------------------
    # 邮件构造
    # ------------------------------------------------------------------

    def _build_message(self, content: Content) -> EmailMessage:
        """构造 multipart/alternative 邮件(HTML + plain text)。"""
        msg = EmailMessage()
        msg["Subject"] = _build_subject(content)
        msg["From"] = self.from_addr
        msg["To"] = ", ".join(self.to_addrs)
        # Date header 帮助邮件客户端排序
        msg["Date"] = datetime.now().strftime("%a, %d %b %Y %H:%M:%S %z")
        # 标记自动生成,部分客户端(Outlook)会降低垃圾邮件评分
        msg["Auto-Submitted"] = "auto-generated"
        msg["X-Mailer"] = "CineRadar/0.1 (+aiosmtplib)"

        text_body = _build_plain_text(content)
        html_body = _build_html(content)
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")
        return msg

    def _build_test_message(self) -> EmailMessage:
        """测试消息。"""
        msg = EmailMessage()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        msg["Subject"] = f"🎬 CineRadar 测试邮件 - {ts}"
        msg["From"] = self.from_addr
        msg["To"] = ", ".join(self.to_addrs)
        msg["Date"] = datetime.now().strftime("%a, %d %b %Y %H:%M:%S %z")
        msg["Auto-Submitted"] = "auto-generated"
        msg["X-Mailer"] = "CineRadar/0.1 (+aiosmtplib)"

        text_body = (
            "🎬 CineRadar 测试邮件\n"
            "=" * 40 + "\n"
            f"发送时间: {ts}\n"
            f"收件人: {', '.join(self.to_addrs)}\n"
            f"SMTP 服务器: {self.host}:{self.port}\n"
            "\n"
            "如果你看到这封邮件,说明 SMTP 配置正确。\n"
        )
        html_body = (
            "<!DOCTYPE html><html><body "
            'style="font-family:Arial,Helvetica,sans-serif;padding:24px">'
            '<div style="max-width:520px;margin:0 auto;background:#fff;'
            'border:1px solid #dadce0;border-radius:10px;padding:24px">'
            '<div style="font-size:12px;color:#1a73e8;font-weight:600;'
            'letter-spacing:0.5px">🎬 CINE RADAR · 测试邮件</div>'
            '<h2 style="margin:8px 0 0 0;color:#202124">配置正常 ✅</h2>'
            f'<p style="color:#3c4043;font-size:14px;line-height:1.6;'
            f'margin-top:12px">'
            f"发送时间: <strong>{escape(ts)}</strong><br>"
            f"收件人: {escape(', '.join(self.to_addrs))}<br>"
            f"SMTP: {escape(self.host)}:{self.port}"
            "</p>"
            "</div></body></html>"
        )
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")
        return msg

    # ------------------------------------------------------------------
    # 实际发送(tenacity 重试)
    # ------------------------------------------------------------------

    async def _send_with_retry(self, msg: EmailMessage) -> None:
        """真正发邮件;失败时 tenacity 重试 3 次。

        重试白名单:**网络/传输层异常**(连接失败、超时、临时性 SMTP 命令失败)。
        不重试 :class:`aiosmtplib.SMTPResponseException` — 它是
        :class:`aiosmtplib.SMTPException` 的子类,但语义上是"服务器明确拒绝"
        (认证失败 535、命令错误 503 等),重试只会让日志里多 3 行同样错误,
        不会改变结果。**必须**用 :func:`retry_if_exception` 谓词而不是
        :func:`retry_if_exception_type` 配 :class:`SMTPException`,否则
        父类匹配会意外捕获 :class:`SMTPResponseException` 并重试 3 次。
        """
        # 谓词:网络/协议层异常 → 重试;SMTPResponseException → 不重试
        def _is_retryable(exc: BaseException) -> bool:
            if isinstance(exc, aiosmtplib.SMTPResponseException):
                # SMTP 服务器明确拒绝(认证失败、命令错误等) — 不重试
                return False
            return isinstance(
                exc, (aiosmtplib.SMTPException, ConnectionError, TimeoutError, OSError)
            )

        retrying = AsyncRetrying(
            stop=stop_after_attempt(DEFAULT_RETRY_ATTEMPTS),
            wait=wait_exponential(multiplier=1, min=1, max=10),
            retry=retry_if_exception(_is_retryable),
            reraise=False,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    await self._send_once(msg)
        except RetryError as e:
            # 兜底:tenacity 内部已经把 last_attempt 暴露出来
            last = e.last_attempt
            cause = last.exception() if last and last.failed else e
            if cause is None:
                raise
            raise cause from e

    async def _send_once(self, msg: EmailMessage) -> None:
        """单次发送(无重试)。"""
        async with aiosmtplib.SMTP(
            hostname=self.host,
            port=self.port,
            username=self.username,
            password=self.password,
            use_tls=self.use_tls,
            start_tls=self.start_tls,
            timeout=self.timeout,
        ) as client:
            # 部分服务器在 STARTTLS 后才允许 AUTH,这里显式 login
            # (aiosmtplib 在 send_message 时如果给了 username/password
            #  会自动调用 login)
            await client.send_message(msg, recipients=self.to_addrs)

    # ------------------------------------------------------------------
    # 公开 send API
    # ------------------------------------------------------------------

    async def send(self, content: Content) -> bool:
        """发送单条 Content 通知邮件到所有收件人。

        - 任一收件人失败不影响其他收件人(底层 SMTP 服务器处理)
        - 全部失败或网络异常时返回 ``False``
        - 永不冒泡异常(失败已记录日志)
        """
        if not self.to_addrs:
            _log.error("email_no_recipients")
            return False
        if not content.title:
            _log.error("email_no_title", content_id=content.id)
            return False

        try:
            msg = self._build_message(content)
            await self._send_with_retry(msg)
        except aiosmtplib.SMTPResponseException as e:
            # SMTP 协议层错误(认证失败 / 命令错误) — 通常是配置问题
            _log.error(
                "email_smtp_error",
                content_id=content.id,
                title=content.title,
                code=e.code,
                message=str(e),
            )
            return False
        except (aiosmtplib.SMTPException, ConnectionError, TimeoutError, OSError) as e:
            _log.error(
                "email_send_failed",
                content_id=content.id,
                title=content.title,
                error=str(e),
            )
            return False
        except smtplib.SMTPException as e:  # 兜底:stdlib 的 SMTP 异常
            _log.error(
                "email_smtplib_error",
                content_id=content.id,
                title=content.title,
                error=str(e),
            )
            return False
        except Exception as e:  # noqa: BLE001
            _log.error(
                "email_unexpected_error",
                content_id=content.id,
                title=content.title,
                error=str(e),
            )
            return False

        _log.info(
            "email_sent",
            content_id=content.id,
            title=content.title,
            recipients=len(self.to_addrs),
            host=self.host,
            port=self.port,
        )
        return True

    async def test_send(self) -> bool:
        """向所有收件人发送一封测试邮件(供 ``cineradar test-notify`` 调用)。"""
        if not self.to_addrs:
            _log.error("email_no_recipients")
            return False
        try:
            msg = self._build_test_message()
            await self._send_with_retry(msg)
        except Exception as e:  # noqa: BLE001
            _log.error("email_test_send_failed", error=str(e))
            return False
        _log.info(
            "email_test_sent",
            recipients=len(self.to_addrs),
            host=self.host,
            port=self.port,
        )
        return True

    async def aclose(self) -> None:
        """EmailNotifier 每次发送都使用 context manager,无状态需关闭。"""
        return None


__all__ = ["EmailNotifier"]
