"""CineRadar 通知渠道包。

各具体渠道(``telegram`` / ``feishu`` / ``discord`` / ``email``)在自身
模块的顶层通过 :func:`register_notifier` 完成注册;新增渠道时,在
本目录添加模块后,在此处 ``import`` 一下以触发注册。
"""

from cineradar.notifiers import base  # noqa: F401
from cineradar.notifiers.base import (  # noqa: F401
    NotifierBase,
    get_notifier,
    list_notifiers,
    register_notifier,
)
from cineradar.notifiers import console  # noqa: F401  -- 触发 ConsoleNotifier 注册
from cineradar.notifiers import email  # noqa: F401  -- 触发 EmailNotifier 注册
from cineradar.notifiers import telegram  # noqa: F401  -- 触发 TelegramNotifier 注册

__all__ = [
    "base",
    "console",
    "email",
    "telegram",
    "NotifierBase",
    "get_notifier",
    "list_notifiers",
    "register_notifier",
]
