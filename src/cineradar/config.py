"""CineRadar 配置加载。

支持 .env(密钥) + YAML(结构化配置)双层加载,优先级:

1. 环境变量(及 .env)覆盖单个值
2. config/local.yaml 覆盖默认结构
3. config/default.yaml 兜底

使用 pydantic-settings + pydantic 进行类型校验。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _find_config_dir() -> Path:
    """定位配置目录(从当前工作目录向上找,直到找到 config/default.yaml)。"""
    cwd = Path.cwd()
    for ancestor in [cwd, *cwd.parents]:
        candidate = ancestor / "config" / "default.yaml"
        if candidate.is_file():
            return ancestor / "config"
    # 兜底:相对 CWD
    return cwd / "config"


class AppConfig(BaseModel):
    name: str = "cineradar"
    version: str = "0.1.0"
    timezone: str = "Asia/Shanghai"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["console", "json"] = "console"


class DatabaseConfig(BaseModel):
    url: str = "sqlite+aiosqlite:///./data/cineradar.db"
    echo: bool = False
    pool_size: int = 5
    max_overflow: int = 10


class SourceEntry(BaseModel):
    enabled: bool = False
    type: Literal["movie", "tv", "anime"] = "movie"
    schedule: str = "0 8 * * *"
    options: dict[str, Any] = Field(default_factory=dict)


class NotifierEntry(BaseModel):
    enabled: bool = False
    options: dict[str, Any] = Field(default_factory=dict)


class SchedulerConfig(BaseModel):
    timezone: str = "Asia/Shanghai"
    max_workers: int = 4
    coalesce: bool = True
    misfire_grace_time: int = 300


class SubscriptionsConfig(BaseModel):
    """订阅规则配置。

    - ``enabled`` 为 False 时,``ContentPipeline`` 跳过过滤,所有
      upsert 出来的新内容都进入通知环节(行为与未启用订阅时一致)。
    - ``config_path`` 是相对于 ``config/`` 目录的 YAML/JSON 文件,
      缺省 ``subscriptions.yaml``。文件不存在时,行为与 ``enabled=False`` 相同
      (只记录一条 warning)。
    """

    enabled: bool = True
    config_path: str = "subscriptions.yaml"


class CineRadarConfig(BaseModel):
    """CineRadar 顶层配置对象。"""

    app: AppConfig = Field(default_factory=AppConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    sources: dict[str, SourceEntry] = Field(default_factory=dict)
    notifiers: dict[str, NotifierEntry] = Field(default_factory=dict)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    subscriptions: SubscriptionsConfig = Field(default_factory=SubscriptionsConfig)


class EnvSettings(BaseSettings):
    """从环境变量 / .env 提取的设置。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    log_level: str = "INFO"
    log_format: str = "console"
    database_url: str = "sqlite+aiosqlite:///./data/cineradar.db"
    timezone: str = "Asia/Shanghai"


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data if isinstance(data, dict) else {}


def load_config(config_dir: Path | None = None) -> CineRadarConfig:
    """加载并合并配置。

    加载顺序:default.yaml -> local.yaml(可选,覆盖)-> 环境变量(覆盖单值)。
    """
    cfg_dir = config_dir or _find_config_dir()

    base = _load_yaml(cfg_dir / "default.yaml")
    local = _load_yaml(cfg_dir / "local.yaml")
    merged: dict[str, Any] = {**base, **local}

    # 环境变量单值覆盖
    env = EnvSettings()
    if "app" not in merged:
        merged["app"] = {}
    merged["app"].setdefault("log_level", env.log_level)
    merged["app"].setdefault("log_format", env.log_format)
    merged["app"].setdefault("timezone", env.timezone)
    if "database" not in merged:
        merged["database"] = {}
    merged["database"].setdefault("url", env.database_url)

    return CineRadarConfig.model_validate(merged)


__all__ = [
    "AppConfig",
    "DatabaseConfig",
    "SourceEntry",
    "NotifierEntry",
    "SchedulerConfig",
    "SubscriptionsConfig",
    "CineRadarConfig",
    "EnvSettings",
    "load_config",
]
