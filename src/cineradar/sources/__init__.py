"""CineRadar 数据源包。

新增数据源时,在本目录下添加模块,使用 ``@register_source`` 装饰器,
然后在 ``__init__`` 末尾 import 一下以触发注册。
"""

from cineradar.sources import base  # noqa: F401
from cineradar.sources.base import (  # noqa: F401
    SourceBase,
    get_source,
    list_sources,
    register_source,
)
from cineradar.sources import tmdb  # noqa: F401  -- 触发 TMDBMovieSource 注册
from cineradar.sources import anilist  # noqa: F401  -- 触发 AniListAnimeSource 注册
from cineradar.sources import tvdb  # noqa: F401  -- 触发 TVDBShowSource 注册

__all__ = [
    "base",
    "tmdb",
    "anilist",
    "tvdb",
    "SourceBase",
    "get_source",
    "list_sources",
    "register_source",
]
