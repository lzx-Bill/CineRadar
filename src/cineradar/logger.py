"""CineRadar 结构化日志(structlog)。

支持两种输出:
- ``console``: 人类可读,带颜色(本地开发)
- ``json``: 机器可读,适合聚合(部署环境)

通过 ``LOG_FORMAT`` / ``LOG_LEVEL`` 环境变量(或 config 配置)切换。
"""

from __future__ import annotations

import logging
import sys
from typing import Any, Literal, cast

import structlog

_LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}


def configure_logging(
    level: str = "INFO",
    fmt: Literal["console", "json"] = "console",
) -> None:
    """配置全局 structlog。重复调用会覆盖。"""
    log_level = _LOG_LEVELS.get(level.upper(), logging.INFO)

    # 共享 processors
    shared_processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=False),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    if fmt == "json":
        processors: list[Any] = [
            *shared_processors,
            structlog.processors.dict_tracebacks,
            structlog.processors.JSONRenderer(),
        ]
    else:
        # console: 给关键事件加颜色
        try:
            processors = [
                *shared_processors,
                structlog.dev.ConsoleRenderer(colors=True),
            ]
        except (ImportError, structlog.exceptions.StructlogError):  # type: ignore[attr-defined]
            processors = [
                *shared_processors,
                structlog.processors.KeyValueRenderer(
                    key_order=["timestamp", "level", "event"]
                ),
            ]

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )

    # 让 stdlib logging 也走 structlog 渲染
    logging.basicConfig(level=log_level, format="%(message)s", stream=sys.stdout)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    if name:
        return cast(structlog.stdlib.BoundLogger, structlog.get_logger(name))
    return cast(structlog.stdlib.BoundLogger, structlog.get_logger())


__all__ = ["configure_logging", "get_logger"]
