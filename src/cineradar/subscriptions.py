"""CineRadar 订阅规则与关键词过滤。

设计目标
--------

- **可读配置优先**:用户用 YAML 写规则,而不是改 Python。
- **多规则并存**:一份内容可以同时命中多条规则(每条规则独立发通知)。
- **短路语义**: ``keywords_exclude`` 命中即排除,其它过滤项(``type`` /
  ``region`` / ``genres`` / ``min_rating`` / ``year`` 范围 / ``keywords_include``)
  全部视为"AND"关系 — 必须全部满足才算命中。
- **空集语义**:任意过滤项为 ``None`` / ``[]`` 都视为"不限制"(skip 这一项)。

核心 API
--------

- :class:`SubscriptionRule` — 单条规则的 dataclass 表示
- :class:`SubscriptionEngine` — 加载 + 评估 + 批量过滤
- :func:`load_rules` / :func:`save_rules` — YAML / JSON 序列化辅助

YAML 示例
---------

参见 ``config/subscriptions.yaml``:

::

    subscriptions:
      - name: cn-hot-movies
        enabled: true
        type_filter: [movie]
        regions: [CN]
        min_rating: 7.0
        keywords_include: [科幻, 动作]
        keywords_exclude: [恐怖, 血腥]
        notifiers: [telegram, feishu]

      - name: jp-anime
        enabled: true
        type_filter: [anime]
        regions: [JP]
        year_min: 2024
        notifiers: []
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from cineradar.db_models import Content
from cineradar.logger import get_logger

_log = get_logger("cineradar.subscriptions")

# Literal 的合法值集合(运行时校验,避免 yaml 写错 type 静默失效)
_VALID_TYPES: tuple[str, ...] = ("movie", "tv", "anime")


# ============================================================
# SubscriptionRule
# ============================================================


@dataclass(slots=True)
class SubscriptionRule:
    """单条订阅规则。

    所有过滤项都是"AND"关系;``keywords_exclude`` 命中即整条排除。
    ``notifiers`` 为空时,本条规则命中的内容会推送给 **所有** 已启用的 notifier。

    Attributes:
        name: 规则唯一名(在配置内唯一,也会作为 ``filter_contents`` 返回 dict 的 key)。
        enabled: 规则开关;``False`` 时 ``filter_contents`` 跳过。
        type_filter: 限定内容类型,如 ``["movie", "anime"]``;``None`` = 不限。
        regions: 限定地区(ISO 3166-1 国家码,如 ``["CN", "US"]``);``None`` = 不限。
            匹配口径:见 :meth:`SubscriptionEngine._match_region`。
        genres: 限定类型/题材(如 ``["科幻", "Drama"]``);``None`` = 不限。
            任一交集命中即通过(or)。
        keywords_include: 标题/概述中包含任一关键词即通过(or);``None`` / ``[]`` = 不限。
        keywords_exclude: 标题/概述中包含任一关键词即整条排除(or);``None`` / ``[]`` = 不限。
        min_rating: 最低评分(0-10),低于此值排除;``None`` = 不限。
        year_min: 最小年份(含);``None`` = 不限。
        year_max: 最大年份(含);``None`` = 不限。
        notifiers: 限定通知渠道名(``["telegram", "email"]``);``[]`` = 全部;
            ``None`` = 全部(同 ``[]``)。
    """

    name: str
    enabled: bool = True
    type_filter: list[Literal["movie", "tv", "anime"]] | None = None
    regions: list[str] | None = None
    genres: list[str] | None = None
    keywords_include: list[str] = field(default_factory=list)
    keywords_exclude: list[str] = field(default_factory=list)
    min_rating: float | None = None
    year_min: int | None = None
    year_max: int | None = None
    notifiers: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------
    # YAML / dict <-> dataclass
    # ------------------------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SubscriptionRule:
        """从 dict 构造(来自 YAML/JSON 的单条规则)。

        缺失字段走 dataclass 默认值;多余的字段被静默忽略(以兼容
        用户在前置版本配置里加了未来字段)。
        """
        if not isinstance(data, dict):
            raise TypeError(
                f"SubscriptionRule.from_dict 期望 dict,得到 {type(data).__name__}"
            )
        if "name" not in data or not data["name"]:
            raise ValueError("规则缺少 name 字段(或为空)")
        # 防御性拷贝:避免 YAML 中的引用被共享
        type_filter = data.get("type_filter")
        if type_filter is not None and not isinstance(type_filter, list):
            raise TypeError(
                f"规则 {data['name']!r} 的 type_filter 应为 list,得到 "
                f"{type(type_filter).__name__}"
            )
        regions = data.get("regions")
        if regions is not None and not isinstance(regions, list):
            raise TypeError(
                f"规则 {data['name']!r} 的 regions 应为 list,得到 "
                f"{type(regions).__name__}"
            )
        genres = data.get("genres")
        if genres is not None and not isinstance(genres, list):
            raise TypeError(
                f"规则 {data['name']!r} 的 genres 应为 list,得到 "
                f"{type(genres).__name__}"
            )

        # 校验 type_filter 合法值(静默丢弃未知值比直接抛错更友好:
        # 写了 typo 时不会让整个 config 加载失败,但会在日志中提示)
        if isinstance(type_filter, list):
            cleaned = [t for t in type_filter if t in _VALID_TYPES]
            unknown = [t for t in type_filter if t not in _VALID_TYPES]
            if unknown:
                _log.warning(
                    "subscriptions.unknown_type",
                    rule=data["name"],
                    unknown=unknown,
                    valid=list(_VALID_TYPES),
                )
            type_filter = cleaned or None

        return cls(
            name=str(data["name"]),
            enabled=bool(data.get("enabled", True)),
            type_filter=type_filter,
            regions=list(regions) if regions is not None else None,
            genres=list(genres) if genres is not None else None,
            keywords_include=list(data.get("keywords_include") or []),
            keywords_exclude=list(data.get("keywords_exclude") or []),
            min_rating=(
                float(data["min_rating"]) if data.get("min_rating") is not None else None
            ),
            year_min=int(data["year_min"]) if data.get("year_min") is not None else None,
            year_max=int(data["year_max"]) if data.get("year_max") is not None else None,
            notifiers=list(data.get("notifiers") or []),
        )

    def to_dict(self) -> dict[str, Any]:
        """序列化为 dict(便于 ``save_rules`` 输出)。"""
        return asdict(self)


# ============================================================
# SubscriptionEngine
# ============================================================


class SubscriptionEngine:
    """订阅规则加载 + 评估引擎。

    实例可复用:加载一次规则,反复调用 :meth:`match` / :meth:`filter_contents`。
    线程安全吗?目前设计是**单线程**(async 单 loop 顺序调用),不做锁。
    """

    def __init__(self, rules: Sequence[SubscriptionRule] | None = None) -> None:
        self._rules: list[SubscriptionRule] = list(rules or [])

    # ------------------------------------------------------------------
    # 规则管理
    # ------------------------------------------------------------------

    @property
    def rules(self) -> list[SubscriptionRule]:
        """所有规则(含 disabled)— 只读视图。"""
        return list(self._rules)

    @property
    def enabled_rules(self) -> list[SubscriptionRule]:
        """所有启用的规则。"""
        return [r for r in self._rules if r.enabled]

    def add_rule(self, rule: SubscriptionRule) -> None:
        """添加规则。同名覆盖,不做去重。"""
        self._rules.append(rule)

    # ------------------------------------------------------------------
    # 加载 / 保存
    # ------------------------------------------------------------------

    @classmethod
    def load_rules(
        cls,
        config_path: str | Path,
    ) -> list[SubscriptionRule]:
        """从 YAML / JSON 配置文件加载规则列表。

        支持的格式:

        - YAML:顶层 ``subscriptions:`` 列表(见 ``config/subscriptions.yaml``)
        - YAML 顶层直接是规则列表(无 wrapper)
        - JSON:与 YAML 同样接受两种结构

        Args:
            config_path: 配置文件路径。

        Returns:
            解析得到的 :class:`SubscriptionRule` 列表(保留顺序,
            ``enabled=False`` 不会被过滤,留给 :attr:`enabled_rules` 兜底)。

        Raises:
            FileNotFoundError: 路径不存在。
            ValueError: 文件存在但解析失败 / 顶层不是 list 或 dict。
        """
        path = Path(config_path)
        if not path.is_file():
            raise FileNotFoundError(f"订阅配置文件不存在: {path}")

        text = path.read_text(encoding="utf-8")
        suffix = path.suffix.lower()
        if suffix in {".yaml", ".yml"}:
            data: Any = yaml.safe_load(text)
        elif suffix == ".json":
            data = json.loads(text)
        else:
            # 嗅探:看起来像 JSON 就用 json,否则 yaml(更宽容)
            stripped = text.strip()
            if stripped.startswith("{") or stripped.startswith("["):
                data = json.loads(text)
            else:
                data = yaml.safe_load(text)

        # 接受两种结构: 顶层 list / 顶层带 'subscriptions' 键的 dict
        if isinstance(data, list):
            raw_rules = data
        elif isinstance(data, dict) and "subscriptions" in data:
            raw_rules = data["subscriptions"]
        else:
            raise ValueError(
                f"订阅配置 {path} 格式错误:期望顶层为 list,或 dict 含 'subscriptions' 键。"
                f"实际得到 {type(data).__name__}"
            )

        if not isinstance(raw_rules, list):
            raise ValueError(
                f"订阅配置 {path} 中 subscriptions 不是 list:"
                f"得到 {type(raw_rules).__name__}"
            )

        rules: list[SubscriptionRule] = []
        names_seen: set[str] = set()
        for entry in raw_rules:
            rule = SubscriptionRule.from_dict(entry)
            if rule.name in names_seen:
                _log.warning(
                    "subscriptions.duplicate_name",
                    name=rule.name,
                    action="keep_first",
                )
                continue
            names_seen.add(rule.name)
            rules.append(rule)
        return rules

    @classmethod
    def from_config_file(cls, config_path: str | Path) -> SubscriptionEngine:
        """构造一个预加载规则的 :class:`SubscriptionEngine`。"""
        rules = cls.load_rules(config_path)
        return cls(rules=rules)

    # ------------------------------------------------------------------
    # 评估
    # ------------------------------------------------------------------

    def match(self, content: Content, rule: SubscriptionRule) -> bool:
        """评估单条 :class:`Content` 是否命中单条规则。

        评估顺序(短路优化 — 廉价在前):
        1. ``keywords_exclude``(None/[] 不限制)
        2. ``type_filter``
        3. ``regions``
        4. ``genres``
        5. ``min_rating``
        6. ``year_min`` / ``year_max``
        7. ``keywords_include``

        只要任一步骤不满足即返回 ``False``;全部满足返回 ``True``。
        """
        if not rule.enabled:
            return False

        # 1) exclude — 命中就排除
        if rule.keywords_exclude and self._any_keyword_hit(
            content, rule.keywords_exclude
        ):
            return False

        # 2) type
        if rule.type_filter is not None and content.type not in rule.type_filter:
            return False

        # 3) region
        if rule.regions is not None and not self._match_region(content, rule.regions):
            return False

        # 4) genres(任一交集)
        if rule.genres is not None and not self._match_genres(content, rule.genres):
            return False

        # 5) min_rating
        if (
            rule.min_rating is not None
            and (content.vote_average is None or content.vote_average < rule.min_rating)
        ):
            return False

        # 6) year 范围
        if rule.year_min is not None or rule.year_max is not None:
            year = content.year
            if year is None:
                # 没年份的内容在有 year 限制时直接排除
                return False
            if rule.year_min is not None and year < rule.year_min:
                return False
            if rule.year_max is not None and year > rule.year_max:
                return False

        # 7) include — 必须命中任一关键词
        return not (
            rule.keywords_include
            and not self._any_keyword_hit(content, rule.keywords_include)
        )

    def filter_contents(
        self,
        contents: Iterable[Content],
        rules: Sequence[SubscriptionRule] | None = None,
    ) -> dict[str, list[Content]]:
        """批量过滤:对每条 enabled 规则,挑出命中的 :class:`Content`。

        同一内容可命中多条规则 — 不去重,保留所有匹配关系(便于"一条新片
        触发多个通知渠道")。

        Args:
            contents: 待过滤的内容列表(可迭代,不必是 list)。
            rules: 用哪批规则评估;``None`` = 用 ``self.enabled_rules``。

        Returns:
            ``{rule_name: [Content, ...]}`` 字典,只包含有命中的规则。
            顺序与 ``rules`` 一致(插入顺序)。
        """
        target_rules = list(rules) if rules is not None else self.enabled_rules
        contents_list = list(contents)  # 只迭代一次

        result: dict[str, list[Content]] = {r.name: [] for r in target_rules}
        for rule in target_rules:
            for content in contents_list:
                if self.match(content, rule):
                    result[rule.name].append(content)
        # 去掉空桶
        return {k: v for k, v in result.items() if v}

    # ------------------------------------------------------------------
    # 内部 helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _haystack(content: Content) -> str:
        """把 title + original_title + overview 拼成一个 lowercase 串。"""
        parts: list[str] = []
        if content.title:
            parts.append(content.title)
        if content.original_title and content.original_title != content.title:
            parts.append(content.original_title)
        if content.overview:
            parts.append(content.overview)
        return " ".join(parts).lower()

    @staticmethod
    def _any_keyword_hit(content: Content, keywords: Sequence[str]) -> bool:
        """title/overview(忽略大小写)中是否包含任一关键词。"""
        if not keywords:
            return False
        haystack = SubscriptionEngine._haystack(content)
        for kw in keywords:
            if not kw:
                continue
            if kw.lower() in haystack:
                return True
        return False

    @staticmethod
    def _match_region(content: Content, regions: Sequence[str]) -> bool:
        """地区匹配。

        Content 没有专门的 ``region`` 字段(每个 source 字段名不一样),
        所以做两件事:

        1. 看 ``raw_data`` 里是否有 ``origin_country`` / ``original_language`` /
           ``region`` 等候选(多源可能不一致,取并集)。
        2. 都没有时,只看 ``original_language``(ISO 639-1 小写,如 ``zh`` / ``en``
           / ``ja``);此时地区用常见对应表做一次宽松匹配。
        """
        if not regions:
            return True  # 防御性:调用方应已处理 None
        regs_norm = {r.strip().upper() for r in regions if r}
        if not regs_norm:
            return True

        # 1) raw_data 里的候选
        raw = content.raw_data or {}
        candidates: set[str] = set()
        for key in ("origin_country", "origin_countries", "region", "countries"):
            val = raw.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        candidates.add(item.strip().upper())
            elif isinstance(val, str):
                # 支持 "CN,US" 或 "CN|US" 这类
                for piece in val.replace("|", ",").split(","):
                    piece = piece.strip()
                    if piece:
                        candidates.add(piece.upper())
        if candidates & regs_norm:
            return True

        # 2) original_language -> 国家码 宽松映射
        lang = (raw.get("original_language") or "").strip().lower() or None
        if not lang:
            # 兜底:看 genre-like 字段 TMDB 用 original_language, RSS 没这字段
            # 没法再推,记 not-matched
            return False
        if lang.upper() in regs_norm:
            return True
        # 常见 ISO 639-1 -> ISO 3166-1
        lang_to_country = {
            "zh": {"CN", "TW", "HK"},
            "ja": {"JP"},
            "ko": {"KR"},
            "en": {"US", "GB", "CA", "AU"},
            "fr": {"FR"},
            "de": {"DE"},
            "es": {"ES", "MX"},
            "it": {"IT"},
            "pt": {"PT", "BR"},
            "ru": {"RU"},
            "hi": {"IN"},
        }
        mapped = lang_to_country.get(lang, set())
        return bool(mapped & regs_norm)

    @staticmethod
    def _match_genres(content: Content, genres: Sequence[str]) -> bool:
        """题材匹配(任一交集)。

        Content 的 ``genres`` 字段格式因源而异(TMDB 用 ``genre_ids: list[int]``,
        AniList 用 ``genres: list[str]``,等等)。这里统一做:

        - 元素是 str:大小写无关,``in`` 判断
        - 元素是 int:把 genres 里的 str 也尝试转 int 再比(无歧义时)
        """
        if not genres:
            return True

        raw_genres = content.genres
        if not raw_genres:
            return False

        # YAML 里 genres 可能是混合类型:str(如 "Horror")或 int(如 27 = TMDB genre_id)。
        # 统一 str-ify 后再 strip,避免 'int' object has no attribute 'strip'。
        wanted_strs = {
            (g.strip() if isinstance(g, str) else str(g).strip())
            for g in genres
            if g
        }
        wanted_strs_lower = {g.lower() for g in wanted_strs}
        wanted_ints: set[int] = set()
        for g in wanted_strs:
            with contextlib.suppress(TypeError, ValueError):
                wanted_ints.add(int(g))

        for g in raw_genres:
            if isinstance(g, str):
                gl = g.strip().lower()
                if gl in wanted_strs_lower:
                    return True
            elif isinstance(g, int) and g in wanted_ints:
                return True
        return False


# ============================================================
# 模块级便利函数
# ============================================================


def load_rules(config_path: str | Path) -> list[SubscriptionRule]:
    """便利函数,等价于 ``SubscriptionEngine.load_rules(config_path)``。"""
    return SubscriptionEngine.load_rules(config_path)


def save_rules(
    rules: Sequence[SubscriptionRule],
    config_path: str | Path,
    *,
    fmt: Literal["yaml", "json"] | None = None,
) -> None:
    """把规则列表保存到 YAML / JSON 文件。

    Args:
        rules: 规则列表。
        config_path: 输出路径。
        fmt: 强制格式;``None`` = 根据文件后缀推断(``.yaml``/``.yml`` = yaml,
            ``.json`` = json;其它后缀默认 yaml)。
    """
    path = Path(config_path)
    if fmt is None:
        suffix = path.suffix.lower()
        fmt = "json" if suffix == ".json" else "yaml"

    payload: list[dict[str, Any]] = [r.to_dict() for r in rules]
    if fmt == "json":
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    else:
        path.write_text(
            yaml.safe_dump(
                {"subscriptions": payload},
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            ),
            encoding="utf-8",
        )


__all__ = [
    "SubscriptionRule",
    "SubscriptionEngine",
    "load_rules",
    "save_rules",
]
