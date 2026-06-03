"""CineRadar 配置加载。

支持 .env(密钥) + YAML(结构化配置)双层加载,优先级:

1. 环境变量(及 .env)覆盖单个值
2. config/local.yaml 覆盖默认结构
3. config/default.yaml 兜底

使用 pydantic-settings + pydantic 进行类型校验。
"""

from __future__ import annotations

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
    """单个数据源的配置项。

    ``enabled`` 是用户"原始意图"(local.yaml 里显式写 true / false);
    ``enabled_mode`` 决定 CLI 运行时怎么从 ``enabled`` + 凭据状态算出**有效**的
    启用态。三个值:

    - ``"auto"``  (默认):自动检测 — 有凭据 / 配置就 enabled=true,没有就
      enabled=false 并在 run-once 里跳过 + WARN。这样 ``--source all``
      在没配 API key 的环境里不会因为 Trakt 缺凭据报 exit 2。
    - ``"always"``:强制 enabled=true,即使没凭据也照常构造(可能
      ``exit 2``,用户自负责)。
    - ``"never"``:强制 enabled=false,即便用户显式 ``enabled: true`` 也不跑。

    设计目的:把"用户期望"和"运行环境能不能跑"分开。凭据是否齐备由
    ``cineradar.cli._resolve_enabled_mode`` 在运行时检查。
    """

    enabled: bool = False
    enabled_mode: Literal["auto", "always", "never"] = "auto"
    type: Literal["movie", "tv", "anime"] = "movie"
    schedule: str = "0 8 * * *"
    options: dict[str, Any] = Field(default_factory=dict)


class NotifierEntry(BaseModel):
    enabled: bool = False
    options: dict[str, Any] = Field(default_factory=dict)


class SchedulerConfig(BaseModel):
    """``serve`` 命令的调度器配置。

    APScheduler 底层参数(``timezone`` / ``max_workers`` / ``coalesce`` /
    ``misfire_grace_time``)来自 v0.2.0 既有 ``scheduler`` 段;v0.3 起
    新增 ``enabled`` / ``cron`` / ``source`` / ``notifier`` 四个字段,
    把"是否要常驻进程跑 cron" + "用什么节奏跑"用配置文件而不是代码
    写死。

    字段语义:

    - ``enabled``:  ``serve`` 启动时如果为 ``False``,CLI 会直接退出
      并提示用户显式 ``--schedule`` 或把 ``enabled`` 改成 ``true``。
      默认 ``False`` — 不强制走常驻模式,跟"外层 cron + ``run-once``"
      部署保持向后兼容。
    - ``cron``:     5 段标准 cron 表达式(``"0 */2 * * *"``),作为
      ``serve`` 的默认调度频率;CLI 上 ``--schedule`` 可覆盖。
    - ``source``:   ``"all"`` 触发跟 ``run-once --source all`` 一样的
      解析路径;``"tmdb,tvdb,anilist"`` 走显式列表。CLI 上 ``--source``
      可覆盖。
    - ``notifier``: 跟 ``run-once --notifier`` 一致。CLI 上 ``--notifier``
      可覆盖。
    """

    timezone: str = "Asia/Shanghai"
    max_workers: int = 4
    coalesce: bool = True
    misfire_grace_time: int = 300
    # serve 模式配置(向后兼容:不强制 enabled=True)
    enabled: bool = False
    cron: str = "0 */2 * * *"
    source: str = "all"
    notifier: str = "telegram"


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
    """从环境变量 / .env 提取的设置。

    设计要点:用 ``None`` 作为 pydantic 的"未设置"标记,这样
    :func:`load_config` 可以区分"环境变量显式覆盖"和"环境变量没设,
    沿用 YAML 里的值"。具体做法见 :func:`load_config`。
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 注意:这些字段用 ``None`` 作为 default — 区分"环境没设"和"环境设了
    # 空字符串"。load_config 用 model_fields_set 判断是否被环境显式设置。
    log_level: str | None = None
    log_format: str | None = None
    database_url: str | None = None
    timezone: str | None = None


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data if isinstance(data, dict) else {}


def load_config(config_dir: Path | None = None) -> CineRadarConfig:
    """加载并合并配置。

    加载顺序:default.yaml → local.yaml(可选,覆盖)→ 环境变量(覆盖单值)。

    环境变量是**最终胜出者**:只要在环境里显式设了 ``DATABASE_URL`` /
    ``LOG_LEVEL`` 等,就会覆盖 YAML 里的值(关键修复 — 旧版用
    ``setdefault`` 不会覆盖,导致 ``DATABASE_URL`` 永远用
    ``default.yaml`` 的值,测试无法用临时 DB)。
    """
    cfg_dir = config_dir or _find_config_dir()

    base = _load_yaml(cfg_dir / "default.yaml")
    local = _load_yaml(cfg_dir / "local.yaml")
    merged: dict[str, Any] = {**base, **local}

    # 环境变量单值覆盖(只要 env 里显式设了就覆盖 YAML)
    env = EnvSettings()
    if "app" not in merged:
        merged["app"] = {}
    if "database" not in merged:
        merged["database"] = {}

    # 用 model_fields_set 判断"环境显式设置了该字段" — 比 sentinel default 干净
    # 排除空字符串(``DATABASE_URL=`` 在 shell 里常见,不应覆盖)
    env_overrides = env.model_dump(exclude_unset=True)
    if "log_level" in env_overrides and env_overrides["log_level"]:
        merged["app"]["log_level"] = env_overrides["log_level"]
    if "log_format" in env_overrides and env_overrides["log_format"]:
        merged["app"]["log_format"] = env_overrides["log_format"]
    if "timezone" in env_overrides and env_overrides["timezone"]:
        merged["app"]["timezone"] = env_overrides["timezone"]
    if "database_url" in env_overrides and env_overrides["database_url"]:
        merged["database"]["url"] = env_overrides["database_url"]

    # database.url 必须有值(其它字段走 model default)
    merged["database"].setdefault("url", "sqlite+aiosqlite:///./data/cineradar.db")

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
