"""CineRadar 数据源包。

新增数据源时,在本目录下添加模块,使用 ``@register_source`` 装饰器,
然后在 ``__init__`` 末尾 import 一下以触发注册。
"""

from cineradar.sources import (
    anilist,  # noqa: F401  -- 触发 AniListAnimeSource 注册
    base,  # noqa: F401
    rss,  # noqa: F401  -- 触发 RSSSource / RSSFixtureSource 注册
    tmdb,  # noqa: F401  -- 触发 TMDBMovieSource 注册
    trakt,  # noqa: F401  -- 触发 TraktSource / TraktFixtureSource 注册
    tvdb,  # noqa: F401  -- 触发 TVDBShowSource 注册
)
from cineradar.sources.base import (  # noqa: F401
    SourceBase,
    get_source,
    list_sources,
    register_source,
)

__all__ = [
    "base",
    "tmdb",
    "anilist",
    "tvdb",
    "trakt",
    "rss",
    "SourceBase",
    "get_source",
    "list_sources",
    "register_source",
]
