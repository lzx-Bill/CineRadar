"""CineRadar 通知渠道注册表与基类。

每个通知渠道(Telegram / 飞书 / Discord / 邮件)实现 ``NotifierBase`` 子类,
并通过 ``@register_notifier`` 装饰器注册到全局注册表。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, ClassVar

from cineradar.db_models import Content
from cineradar.exceptions import NotifierError


class NotifierBase(ABC):
    """所有通知渠道的抽象基类。"""

    #: 注册名(子类必须设置唯一值,例如 'telegram' / 'feishu' / 'email')
    name: ClassVar[str] = ""

    def __init__(self, config: Any = None) -> None:
        self.config = config

    @abstractmethod
    async def send(self, content: Content) -> bool:
        """发送单条内容通知。

        返回 ``True`` 表示成功,``False`` 表示失败(失败不抛异常,
        由上层决定如何处理 — 一般会记录到 ``ContentNotified`` 表)。
        """


# ---- 全局注册表 ----
_REGISTRY: dict[str, type[NotifierBase]] = {}


def register_notifier(cls: type[NotifierBase]) -> type[NotifierBase]:
    """装饰器:把通知类注册到全局表。"""
    if not cls.name:
        raise ValueError(f"{cls.__name__}.name 必须设置")
    if cls.name in _REGISTRY:
        raise ValueError(f"通知渠道 {cls.name!r} 已注册过")
    _REGISTRY[cls.name] = cls
    return cls


def get_notifier(name: str) -> type[NotifierBase]:
    if name not in _REGISTRY:
        raise NotifierError(
            f"未知通知渠道: {name!r}(已注册: {sorted(_REGISTRY)})"
        )
    return _REGISTRY[name]


def list_notifiers() -> list[str]:
    return sorted(_REGISTRY)


__all__ = [
    "NotifierBase",
    "register_notifier",
    "get_notifier",
    "list_notifiers",
]
