"""CineRadar Trakt 数据源适配器(占位实现)。

Trakt 是社区驱动的影视追踪服务,提供 trending / anticipated / popular
等多类榜单。本模块是 **Phase 2 集成期的占位实现**:

- 真实适配器尚未实现(需要 OAuth + 复杂分页 + 名单重映射)。
- 已通过 :func:`register_source` 注册到全局表,所以 ``--source trakt``
  在 CLI 不会报"未知数据源"。
- :meth:`fetch` 行为:打一条 WARNING 日志后返回空列表,不抛异常。
  这样在 ``--source all`` 跑全量时,Trakt 这一路静默跳过,不影响其他源。

后续实装要点(留给 Phase 3):

- ``TRAKT_CLIENT_ID`` + ``TRAKT_CLIENT_SECRET``(OAuth app creds)
- 端点:``/movies/trending``, ``/movies/anticipated``,
  ``/shows/trending``, ``/shows/anticipated`` 等
- 字段映射(Trakt 用 ``title`` / ``year`` / ``ids``(tmdb/imdb/tvdb slug),
  几乎一一对应)
- 限速:GET 允许 1000 req/5min(官方 GET 限制),保守按 4 req/s
"""

from __future__ import annotations

from typing import ClassVar

from cineradar.db_models import Content
from cineradar.logger import get_logger
from cineradar.sources.base import SourceBase, register_source

_log = get_logger("cineradar.sources.trakt")


@register_source
class TraktSource(SourceBase):
    """Trakt 数据源占位。

    当前行为:

    - :attr:`name` = ``"trakt"``(已注册,CLI 可识别)
    - :meth:`fetch` 打一条 WARNING 后返回 ``[]``,不让其他源受影响
    - :meth:`aclose` 是 no-op(没资源要释放)

    未来实装后,把 :meth:`fetch` 换成真实逻辑即可,注册表无需改动。
    """

    name: ClassVar[str] = "trakt"

    def __init__(self, config: object = None) -> None:
        super().__init__(config)
        self._warned = False  # 每个 source 实例只 warn 一次(避免日志洪水)

    async def fetch(self) -> list[Content]:
        """占位实现:目前不调任何外部 API,直接返回空列表。"""
        if not self._warned:
            _log.warning(
                "trakt_source_not_implemented",
                msg=(
                    "Trakt 源尚未实装,跳过本轮拉取。"
                    " 设置 TRAKT_CLIENT_ID / TRAKT_CLIENT_SECRET 后会启用完整实现。"
                ),
            )
            self._warned = True
        return []

    async def aclose(self) -> None:
        """没有资源要释放;保留方法签名以匹配 SourceBase 习惯用法。"""
        return None


__all__ = ["TraktSource"]
