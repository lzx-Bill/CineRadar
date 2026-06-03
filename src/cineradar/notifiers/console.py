"""控制台(stdout)通知渠道 — 用于 mock 演示和本地调试。

不调用任何外部服务,直接把 :class:`Content` 渲染后的卡片打印到 stdout。
通常作为 ``--notifier console --mock-data`` 组合使用,让没 API key 的用户
也能看到完整 pipeline 跑通的效果。

激活方式::

    python -m cineradar run-once --source tmdb --notifier console --mock-data

Windows 兼容性
--------------
Windows 默认 stdout 编码是 GBK(cp936),无法编码 emoji / 区块字符。本 notifier
启动时尝试 ``sys.stdout.reconfigure(encoding='utf-8')``;若不支持
(Python < 3.7 或重定向到非 reconfigure 流),会 fallback 到 ``errors='replace'``
确保不抛异常。
"""

from __future__ import annotations

import contextlib
import sys
from typing import ClassVar

from cineradar.db_models import Content
from cineradar.logger import get_logger
from cineradar.notifiers.base import NotifierBase, register_notifier

_log = get_logger("cineradar.notifiers.console")


def _ensure_utf8_stdout() -> None:
    """Best-effort 把 stdout 切到 UTF-8,Windows GBK 终端也支持。"""
    # Python < 3.7 / 已经被占用 → 改不了也无伤大雅
    with contextlib.suppress(AttributeError, ValueError):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]


@register_notifier
class ConsoleNotifier(NotifierBase):
    """把内容卡片打印到 stdout 的 notifier(无外部依赖)。"""

    name: ClassVar[str] = "console"

    def __init__(self, config: object = None) -> None:
        super().__init__(config)
        self._sent: list[int] = []
        self._failed: list[tuple[int, str]] = []
        _ensure_utf8_stdout()

    def _format_card(self, content: Content) -> str:
        title = content.title or "(无标题)"
        year = f"({content.year})" if content.year else ""
        meta: list[str] = []
        if content.vote_average is not None:
            meta.append(f"⭐ {content.vote_average:.1f}/10")
        if content.release_date:
            meta.append(f"📅 {content.release_date}")
        if content.tmdb_id is not None:
            meta.append(f"🆔 TMDB:{content.tmdb_id}")
        meta_str = " | ".join(meta) if meta else "(无元数据)"
        overview = content.overview or "(无简介)"
        if len(overview) > 200:
            overview = overview[:200] + "..."
        return (
            f"\n┌─ 🎬 新片速递 ─────────────────────\n"
            f"│ 标题:{title} {year}\n"
            f"│ 元数据:{meta_str}\n"
            f"│ 简介:{overview}\n"
            f"└{'─' * 32}\n"
        )

    async def send(self, content: Content) -> bool:
        """打印到 stdout。失败情形:title 为空 / stdout 写失败。"""
        if not content.title:
            self._failed.append((content.id or 0, "title 为空"))
            return False
        try:
            # 双重保护:即使 reconfigure 失败,print 自身用 errors='replace'
            # 会把无法编码的字符替换成 '?',不会抛异常
            print(self._format_card(content), flush=True)
            self._sent.append(content.id or 0)
            return True
        except Exception as e:  # noqa: BLE001
            _log.error(
                "console_send_failed",
                content_id=content.id,
                error=str(e),
            )
            self._failed.append((content.id or 0, str(e)))
            return False

    async def aclose(self) -> None:
        """ConsoleNotifier 不持有任何资源,这里仅做兼容。"""
        return None


__all__ = ["ConsoleNotifier"]
