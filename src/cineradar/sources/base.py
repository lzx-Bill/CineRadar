"""CineRadar 数据源注册表与基类。

每个数据源(TMDB / TVDB / AniList / Trakt / RSS)实现 ``SourceBase`` 子类,
并通过 ``@register_source`` 装饰器注册到全局注册表。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, ClassVar

from cineradar.db_models import Content
from cineradar.exceptions import SourceError


class SourceBase(ABC):
    """所有数据源的抽象基类。"""

    #: 注册名(子类必须设置唯一值,例如 'tmdb' / 'tvdb' / 'anilist')
    name: ClassVar[str] = ""

    def __init__(self, config: Any = None) -> None:
        self.config = config

    @abstractmethod
    async def fetch(self) -> list[Content]:
        """拉取当前周期的所有新内容。

        实现方负责:
        1. 调外部 API
        2. 解析 + 字段映射
        3. 转为 ``Content`` 实例列表
        4. 失败时抛 ``SourceError``(不返回部分结果)
        """


# ---- 全局注册表 ----
_REGISTRY: dict[str, type[SourceBase]] = {}


def register_source(cls: type[SourceBase]) -> type[SourceBase]:
    """装饰器:把数据源类注册到全局表。"""
    if not cls.name:
        raise ValueError(f"{cls.__name__}.name 必须设置")
    if cls.name in _REGISTRY:
        raise ValueError(f"数据源 {cls.name!r} 已注册过")
    _REGISTRY[cls.name] = cls
    return cls


def get_source(name: str) -> type[SourceBase]:
    if name not in _REGISTRY:
        raise SourceError(f"未知数据源: {name!r}(已注册: {sorted(_REGISTRY)})")
    return _REGISTRY[name]


def list_sources() -> list[str]:
    return sorted(_REGISTRY)


__all__ = [
    "SourceBase",
    "register_source",
    "get_source",
    "list_sources",
]
