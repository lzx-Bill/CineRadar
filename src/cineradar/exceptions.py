"""CineRadar 自定义异常体系。

所有 CineRadar 模块抛出的异常都应继承自 :class:`CineRadarError`,
便于上层做统一的异常捕获与日志记录。异常链 (``raise ... from ...``)
必须保留原始异常,方便排查问题。
"""

from __future__ import annotations


class CineRadarError(Exception):
    """CineRadar 所有异常的基类。

    捕获该异常即可捕获 CineRadar 抛出的所有业务异常。
    """


class ConfigError(CineRadarError):
    """配置加载或解析失败。"""


class SourceError(CineRadarError):
    """数据源拉取或解析失败。"""


class NotifierError(CineRadarError):
    """通知渠道发送失败。"""


class DatabaseError(CineRadarError):
    """数据库操作失败。"""


class PipelineError(CineRadarError):
    """内容处理流水线(去重 / 合并 / 持久化)失败。"""


__all__ = [
    "CineRadarError",
    "ConfigError",
    "SourceError",
    "NotifierError",
    "DatabaseError",
    "PipelineError",
]
