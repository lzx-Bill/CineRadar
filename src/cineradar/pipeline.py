"""CineRadar 端到端内容流水线。

把"数据源 → 去重 → 订阅过滤 → 通知"四段串成一次完整运行。提供 CLI 的
``run-once`` 入口,以及后续 :class:`apscheduler` 周期调度的基础构件。

核心约束
--------
- **异常隔离**:任一子步骤失败都不能阻塞后续;
  ``source.fetch`` 抛错不阻塞整体(只是当次没内容),
  ``notifier.send`` 抛错只标记该条失败。
- **可重入**:同一条内容在 ``N`` 小时内已经成功通知过的,
  即使重新 ``run()`` 也不会再发一次。
- **不漏不重**:通过 :class:`Deduplicator` 保证内容侧不重复入库,
  通过 ``content_notified`` 表保证通知侧不重复发送。
- **可配置过滤**:可选的 :class:`SubscriptionEngine` 在去重后、通知前
  做关键词 / 类型 / 地区 / 评分 / 年份过滤;引擎为 None 时直通(向后兼容)。
- **多源支持**:一个 pipeline 实例可同时跑多个 :class:`SourceBase` —
  ``run()`` 会对每个 source 顺序跑 fetch→dedup→filter→notify,
  最终聚合成一条 :class:`RunResult`,同时保留每个 source 的明细在
  :attr:`RunResult.per_source`,便于诊断。

流水线
------
1. :meth:`ContentPipeline.run` 对每个 source 调 :meth:`source.fetch`
   拉取原始内容列表。
2. 对每条 :class:`Content` 调用 :meth:`Deduplicator.upsert` 入库;
   ``is_new=True`` 时记为新内容,``is_new=False`` 时记为去重命中。
3. (可选)用 :class:`SubscriptionEngine` 过滤新内容,匹配至少一条规则的
   才进入下一步;其它记为 ``filtered``。
4. 过滤掉"在最近 N 小时内已被同渠道成功通知过"的内容,避免重复推送。
5. 对新内容调用每个 notifier 的 :meth:`send`,记录每条结果到 ``content_notified``。
6. 汇总为 :class:`RunResult` 返回。

示例
----
::

    pipeline = ContentPipeline(
        sources=[TMDBMovieSource(), TVDBShowSource(), AniListAnimeSource()],
        notifiers=[TelegramNotifier(), FeishuNotifier(), ConsoleNotifier()],
        deduplicator=Deduplicator(session_factory),
        db_session_factory=session_factory,
        subscription_engine=SubscriptionEngine.from_config_file("config/subscriptions.yaml"),
    )
    result = await pipeline.run()
    print(result)
    print(result.per_source)  # {"tmdb": RunResult(...), "tvdb": RunResult(...), ...}
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, ClassVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cineradar.db_models import Content, ContentNotified
from cineradar.dedup import Deduplicator
from cineradar.logger import get_logger
from cineradar.notifiers.base import NotifierBase
from cineradar.sources.base import SourceBase
from cineradar.subscriptions import SubscriptionEngine

_log = get_logger("cineradar.pipeline")


# ============================================================
# RunResult
# ============================================================


@dataclass(slots=True)
class RunResult:
    """一次 ``run()`` 调用的统计结果。

    Attributes:
        fetched: 数据源本轮拉到的原始条数(异常时可能为 0)。
        new: 经去重后被识别为新内容的条数(写入或合并到 content 表)。
        deduplicated: 经去重后命中已有记录的条数(未产生新内容行)。
        filtered: 经订阅规则过滤掉的新内容条数(已入库但不在任何规则的
            notifiers 范围里);多规则命中时只算 1 次,跟 ``new`` 一样按内容计。
        notified: 成功发送给至少一个 notifier 的条数(一个 content + 一个 notifier = 1)。
        failed: 通知发送失败的条数(content × notifier 组合计数)。
        errors: 子步骤异常的人类可读描述(用于日志或 CLI 输出)。
        per_source: 多源模式下,每个 source 各自的 ``RunResult``(单源时
            包含一个 key,等于当前 source 的 name);用于诊断哪个 source 慢 /
            哪个 source 全是 dedup。
    """

    fetched: int = 0
    new: int = 0
    deduplicated: int = 0
    filtered: int = 0
    notified: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    per_source: dict[str, RunResult] = field(default_factory=dict)

    def __str__(self) -> str:
        return (
            f"RunResult(fetched={self.fetched} new={self.new} "
            f"deduplicated={self.deduplicated} filtered={self.filtered} "
            f"notified={self.notified} failed={self.failed} "
            f"errors={len(self.errors)} sources={list(self.per_source)})"
        )

    def to_table(self) -> str:
        """格式化为 CLI 表格(简单的等宽列对齐,避免引入 rich 依赖)。"""
        rows: list[tuple[str, str]] = [
            ("fetched", str(self.fetched)),
            ("new", str(self.new)),
            ("deduplicated", str(self.deduplicated)),
            ("filtered", str(self.filtered)),
            ("notified", str(self.notified)),
            ("failed", str(self.failed)),
        ]
        label_w = max(len(r[0]) for r in rows)
        lines = ["Pipeline result:"]
        for label, value in rows:
            lines.append(f"  {label:<{label_w}} = {value}")
        if self.per_source:
            lines.append("")
            lines.append("Per-source breakdown:")
            for name, sub in self.per_source.items():
                lines.append(
                    f"  {name}: fetched={sub.fetched} new={sub.new} "
                    f"dedup={sub.deduplicated} filtered={sub.filtered} "
                    f"notified={sub.notified} failed={sub.failed}"
                )
        if self.errors:
            lines.append("")
            lines.append(f"Errors ({len(self.errors)}):")
            for e in self.errors:
                lines.append(f"  - {e}")
        return "\n".join(lines)


# ============================================================
# ContentPipeline
# ============================================================


class ContentPipeline:
    """端到端内容流水线:数据源 → 去重 → 订阅过滤 → 通知 → 持久化。

    支持单源(:attr:`source`)和多源(:attr:`sources`)两种初始化方式;
    内部统一存为 ``self._sources: list[SourceBase]``,``run()`` 串行
    跑每个 source,把结果累加到顶层 :class:`RunResult`。
    """

    # 通知去重窗口:同一 (content, notifier) 在此窗口内只发一次(默认 24h)
    DEFAULT_NOTIFY_DEDUP_HOURS: ClassVar[int] = 24

    def __init__(
        self,
        notifiers: Sequence[NotifierBase],
        deduplicator: Deduplicator,
        db_session_factory: async_sessionmaker[AsyncSession],
        source: SourceBase | None = None,
        sources: Sequence[SourceBase] | None = None,
        *,
        notify_dedup_hours: int | None = None,
        subscription_engine: SubscriptionEngine | None = None,
    ) -> None:
        # 归一化为内部列表
        source_list: list[SourceBase] = []
        if sources:
            source_list.extend(sources)
        if source is not None:
            source_list.append(source)
        if not source_list:
            raise ValueError(
                "ContentPipeline 至少需要一个 source(传 source= 或 sources=)"
            )
        # 同名 source 警告 + 去重(避免同一源被无意义跑两遍)
        seen: set[str] = set()
        deduped: list[SourceBase] = []
        for s in source_list:
            sname = getattr(s, "name", "") or s.__class__.__name__
            if sname in seen:
                _log.warning(
                    "pipeline.duplicate_source",
                    source=sname,
                    action="keep_first",
                )
                continue
            seen.add(sname)
            deduped.append(s)
        if not deduped:
            raise ValueError("ContentPipeline 至少需要一个唯一的 source")

        self._sources: list[SourceBase] = deduped
        self._notifiers: list[NotifierBase] = list(notifiers)
        self._dedup = deduplicator
        self._session_factory = db_session_factory
        self._notify_dedup_hours = (
            int(notify_dedup_hours)
            if notify_dedup_hours is not None
            else self.DEFAULT_NOTIFY_DEDUP_HOURS
        )
        # 订阅引擎:None = 不过滤(向后兼容)
        self._subscription_engine = subscription_engine

    @property
    def sources(self) -> list[SourceBase]:
        """内部 source 列表(只读视图)。"""
        return list(self._sources)

    @property
    def source_names(self) -> list[str]:
        """所有 source 的注册名(诊断用)。"""
        return [getattr(s, "name", "") or s.__class__.__name__ for s in self._sources]

    # ------------------------------------------------------------------
    # 公开入口
    # ------------------------------------------------------------------

    async def run(self) -> RunResult:
        """执行一次完整的 fetch → dedup → filter → notify 流水线。

        多源时:对每个 source 顺序跑单源流水线(共享 dedup / notifiers /
        subscription_engine),结果累加到顶层 :class:`RunResult`,
        每个 source 的明细放在 :attr:`RunResult.per_source`。
        """
        aggregate = RunResult()

        for src in self._sources:
            sname = getattr(src, "name", "") or src.__class__.__name__
            sub = await self._run_single_source(src)
            aggregate.per_source[sname] = sub
            aggregate.fetched += sub.fetched
            aggregate.new += sub.new
            aggregate.deduplicated += sub.deduplicated
            aggregate.filtered += sub.filtered
            aggregate.notified += sub.notified
            aggregate.failed += sub.failed
            aggregate.errors.extend(sub.errors)

        _log.info(
            "pipeline.done",
            fetched=aggregate.fetched,
            new=aggregate.new,
            deduplicated=aggregate.deduplicated,
            filtered=aggregate.filtered,
            notified=aggregate.notified,
            failed=aggregate.failed,
            sources=self.source_names,
        )
        return aggregate

    # ------------------------------------------------------------------
    # 单源流水线(原 run() 的核心逻辑)
    # ------------------------------------------------------------------

    async def _run_single_source(self, source: SourceBase) -> RunResult:
        """对单个 source 跑一遍 fetch → dedup → filter → notify。

        异常隔离:source.fetch 抛错不阻塞本 source 后续;
        单条 upsert 失败只记 error,继续后面的内容。
        """
        result = RunResult()
        sname = getattr(source, "name", "") or source.__class__.__name__

        # 1. 拉取
        try:
            contents = await source.fetch()
        except Exception as e:  # noqa: BLE001
            msg = f"[{sname}] source.fetch 失败: {e}"
            _log.error("pipeline.source_failed", source=sname, error=str(e))
            result.errors.append(msg)
            return result

        result.fetched = len(contents)
        if not contents:
            _log.info("pipeline.empty_fetch", source=sname)
            return result

        # 2. 去重 / 入库
        #   upsert 抛错时单条记 error,继续后面的内容
        #   只把 is_new=True 的内容送进 to_notify;is_new=False 表示这条
        #   内容之前已经在 DB 里(可能是上次 run 拉到的,也可能是本次 fetch
        #   里重复条目),不需要再发通知。
        new_candidates: list[Content] = []  # 仅 is_new=True 的内容
        for content in contents:
            try:
                saved, created = await self._dedup.upsert(content)
            except Exception as e:  # noqa: BLE001
                msg = (
                    f"[{sname}] dedup.upsert 失败 "
                    f"({getattr(content, 'title', '?')!r}): {e}"
                )
                _log.error(
                    "pipeline.upsert_failed",
                    source=sname,
                    error=str(e),
                    title=content.title,
                )
                result.errors.append(msg)
                continue
            if created:
                result.new += 1
                new_candidates.append(saved)
            else:
                result.deduplicated += 1

        if not new_candidates:
            return result

        # 2.5. 订阅规则过滤(可选)
        #   engine 为 None / 无 enabled 规则时,直接放行。
        #   命中至少一条规则的内容进入下一阶段;否则记 filtered=1。
        #   后续的"已通知过"过滤再针对"通过订阅"的子集做。
        if self._subscription_engine is not None and self._subscription_engine.enabled_rules:
            rule_hits = self._subscription_engine.filter_contents(new_candidates)
            allowed_ids: set[int] = set()
            for contents in rule_hits.values():
                for c in contents:
                    if c.id is not None:
                        allowed_ids.add(c.id)
            if not allowed_ids:
                # 没有任何新内容通过订阅 → 全部记为 filtered
                result.filtered = len(new_candidates)
                _log.info(
                    "pipeline.all_filtered",
                    source=sname,
                    total=len(new_candidates),
                    rules=len(self._subscription_engine.enabled_rules),
                )
                return result
            before = len(new_candidates)
            new_candidates = [
                c for c in new_candidates if c.id in allowed_ids
            ]
            result.filtered = before - len(new_candidates)
            if result.filtered:
                _log.info(
                    "pipeline.subscription_filtered",
                    source=sname,
                    kept=len(new_candidates),
                    filtered=result.filtered,
                )

        if not new_candidates:
            return result

        # 3. 过滤:已被同渠道在窗口内成功通知过的,跳过
        #   这一步处理"上次 run 通知过、本次 run 又抓到"的边界情况。
        to_notify: list[Content] = []
        for saved in new_candidates:
            assert saved.id is not None
            already = await self._find_recent_success(
                content_id=saved.id,
                within_hours=self._notify_dedup_hours,
            )
            if already:
                _log.debug(
                    "pipeline.skip_recent_notified",
                    source=sname,
                    content_id=saved.id,
                    title=saved.title,
                )
                continue
            to_notify.append(saved)

        if not to_notify:
            return result

        # 4. 推送给所有 notifier,记录结果
        for saved in to_notify:
            assert saved.id is not None
            for notifier in self._notifiers:
                ok = await self._safe_send(notifier, saved)
                await self._record_notification(
                    content_id=saved.id,
                    notifier_name=notifier.name,
                    status="success" if ok else "failed",
                    error=None if ok else "send returned False",
                )
                if ok:
                    result.notified += 1
                else:
                    result.failed += 1

        return result

    # ------------------------------------------------------------------
    # 内部 helpers
    # ------------------------------------------------------------------

    async def _safe_send(
        self, notifier: NotifierBase, content: Content
    ) -> bool:
        """包一层 try/except,永不冒泡。"""
        try:
            return bool(await notifier.send(content))
        except Exception as e:  # noqa: BLE001
            _log.error(
                "pipeline.notifier_raised",
                notifier=notifier.name,
                content_id=content.id,
                error=str(e),
            )
            return False

    async def _find_recent_success(
        self, *, content_id: int, within_hours: int
    ) -> bool:
        """同 (content_id, notifier_name, status=success) 在最近 N 小时内是否存在。"""
        cutoff = datetime.utcnow() - timedelta(hours=within_hours)
        try:
            async with self._session_factory() as session:
                stmt = (
                    select(ContentNotified.id)
                    .where(
                        ContentNotified.content_id == content_id,
                        ContentNotified.status == "success",
                        ContentNotified.notified_at >= cutoff,
                    )
                    .limit(1)
                )
                row = (await session.execute(stmt)).scalar_one_or_none()
                return row is not None
        except Exception as e:  # noqa: BLE001
            # 查询失败:默认不过滤(后续会发,但失败时记错误)
            _log.error(
                "pipeline.recent_check_failed",
                content_id=content_id,
                error=str(e),
            )
            return False

    async def _record_notification(
        self,
        *,
        content_id: int,
        notifier_name: str,
        status: str,
        error: str | None,
    ) -> None:
        """把 (content_id, notifier_name, status, error) 写入 content_notified。"""
        try:
            async with self._session_factory() as session:
                row = ContentNotified(
                    content_id=content_id,
                    notifier_name=notifier_name,
                    status=status,
                    error=error,
                )
                session.add(row)
                await session.commit()
        except Exception as e:  # noqa: BLE001
            # 记录失败不应阻塞流水线
            _log.error(
                "pipeline.record_notification_failed",
                content_id=content_id,
                notifier=notifier_name,
                error=str(e),
            )


# ============================================================
# Mock source(for CLI --mock-data)
# ============================================================


class FixtureSource(SourceBase):
    """从 fixture JSON 读取 TMDB 电影列表的伪 source。

    fixture 路径: ``src/cineradar/fixtures/tmdb_movies.json``。
    文件结构遵循 TMDB API 的 ``/movie/{list}`` 返回:
    ``{"page": 1, "results": [...], "total_pages": N, "total_results": M}``。

    注:本类**不做**内部去重,让流水线层的 :class:`Deduplicator` 处理,
    以便测试 fixture 中"看似重复"的条目(同 id 不同字段)能被正确合并。
    """

    name: ClassVar[str] = "tmdb_fixture"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        # 默认 fixture 路径:src/cineradar/fixtures/tmdb_movies.json
        import os
        from pathlib import Path

        # 1) 显式 config 优先
        path_str: str | None = None
        if config is not None:
            if isinstance(config, dict):
                path_str = config.get("fixture_path")
            elif hasattr(config, "options") and isinstance(config.options, dict):
                path_str = config.options.get("fixture_path")
        # 2) 环境变量次之
        if not path_str:
            path_str = os.environ.get("CINERADAR_TMDB_FIXTURE")
        # 3) 兜底:本文件同目录的 fixtures/tmdb_movies.json
        if not path_str:
            here = Path(__file__).resolve().parent
            path_str = str(here / "fixtures" / "tmdb_movies.json")
        self._path = Path(path_str)

    async def fetch(self) -> list[Content]:
        """读取 fixture JSON 并转换为 :class:`Content` 列表(不内部去重)。"""
        import json

        from cineradar.sources.tmdb import _to_content  # 复用真实字段映射

        if not self._path.is_file():
            raise FileNotFoundError(
                f"TMDB fixture 文件不存在: {self._path}\n"
                f"  提示:fixture 应放在 src/cineradar/fixtures/tmdb_movies.json"
            )

        with self._path.open("r", encoding="utf-8") as f:
            payload = json.load(f)

        if not isinstance(payload, dict) or "results" not in payload:
            raise ValueError(
                f"fixture {self._path} 格式错误:期望 {{'results': [...]}}"
            )

        results = payload["results"]
        if not isinstance(results, list):
            raise ValueError(f"fixture {self._path}.results 不是列表")

        return [_to_content(item) for item in results if isinstance(item, dict)]


class TVDBFixtureSource(SourceBase):
    """TVDB 集成测试 fixture 读取 source。

    读取 ``src/cineradar/fixtures/tvdb_shows.json``,结构遵循
    TVDB v4 ``/series/{id}/extended`` 返回的单条 series 对象 — 但
    文件里我们用 ``{"series": [...]}`` 包一层以便一个文件存多条。

    每条 series 走 :func:`cineradar.sources.tvdb._to_content` 做字段映射,
    保证与真实 API 行为一致(同样的 ``source="tvdb"`` / ``type="tv"`` /
    ``tvdb_id`` / ``siteRating`` 等)。
    """

    name: ClassVar[str] = "tvdb_fixture"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        import os
        from pathlib import Path

        path_str: str | None = None
        if config is not None:
            if isinstance(config, dict):
                path_str = config.get("fixture_path")
            elif hasattr(config, "options") and isinstance(config.options, dict):
                path_str = config.options.get("fixture_path")
        if not path_str:
            path_str = os.environ.get("CINERADAR_TVDB_FIXTURE")
        if not path_str:
            here = Path(__file__).resolve().parent
            path_str = str(here / "fixtures" / "tvdb_shows.json")
        self._path = Path(path_str)

    async def fetch(self) -> list[Content]:
        import json

        from cineradar.sources.tvdb import _to_content  # 复用真实字段映射

        if not self._path.is_file():
            raise FileNotFoundError(
                f"TVDB fixture 文件不存在: {self._path}\n"
                f"  提示:fixture 应放在 src/cineradar/fixtures/tvdb_shows.json"
            )

        with self._path.open("r", encoding="utf-8") as f:
            payload = json.load(f)

        if not isinstance(payload, dict) or "series" not in payload:
            raise ValueError(
                f"fixture {self._path} 格式错误:期望 {{'series': [...]}}"
            )

        series = payload["series"]
        if not isinstance(series, list):
            raise ValueError(f"fixture {self._path}.series 不是列表")

        return [_to_content(item) for item in series if isinstance(item, dict)]


class AniListFixtureSource(SourceBase):
    """AniList 集成测试 fixture 读取 source。

    读取 ``src/cineradar/fixtures/anilist_anime.json``,结构遵循
    AniList ``Page.media`` 数组中的单条 media 对象 — 但文件里我们用
    ``{"media": [...]}`` 包一层以便一个文件存多条。

    每条 media 走 :func:`cineradar.sources.anilist._to_content` 做字段映射,
    保证 ``source="anilist"`` / ``type="anime"`` / ``anilist_id`` /
    ``averageScore`` 等与真实 API 一致。
    """

    name: ClassVar[str] = "anilist_fixture"

    def __init__(self, config: Any = None) -> None:
        super().__init__(config)
        import os
        from pathlib import Path

        path_str: str | None = None
        if config is not None:
            if isinstance(config, dict):
                path_str = config.get("fixture_path")
            elif hasattr(config, "options") and isinstance(config.options, dict):
                path_str = config.options.get("fixture_path")
        if not path_str:
            path_str = os.environ.get("CINERADAR_ANILIST_FIXTURE")
        if not path_str:
            here = Path(__file__).resolve().parent
            path_str = str(here / "fixtures" / "anilist_anime.json")
        self._path = Path(path_str)

    async def fetch(self) -> list[Content]:
        import json

        from cineradar.sources.anilist import _to_content  # 复用真实字段映射

        if not self._path.is_file():
            raise FileNotFoundError(
                f"AniList fixture 文件不存在: {self._path}\n"
                f"  提示:fixture 应放在 src/cineradar/fixtures/anilist_anime.json"
            )

        with self._path.open("r", encoding="utf-8") as f:
            payload = json.load(f)

        if not isinstance(payload, dict) or "media" not in payload:
            raise ValueError(
                f"fixture {self._path} 格式错误:期望 {{'media': [...]}}"
            )

        media = payload["media"]
        if not isinstance(media, list):
            raise ValueError(f"fixture {self._path}.media 不是列表")

        return [_to_content(item) for item in media if isinstance(item, dict)]


# 显式注册到全局表,CLI 可通过 ``--source <name>_fixture`` 拉取 fixture
from cineradar.sources.base import register_source  # noqa: E402

register_source(FixtureSource)
register_source(TVDBFixtureSource)
register_source(AniListFixtureSource)


# ============================================================
# Mock source 映射表
# ============================================================

# 真实 source name → 对应 fixture source 类的映射。
# CLI 在 ``--mock-data`` 模式下用这张表把每个 --source 切到 fixture 版。
# 顺序:CLI 优先用 get_source(mock_name) 拿到类,然后直接构造;这样
# fixture source 走的是和其他 source 同一套 SourceBase 协议,Pipeline
# 不需要为 mock 写特殊分支。
MOCK_SOURCE_MAPPING: dict[str, str] = {
    "tmdb": "tmdb_fixture",
    "tvdb": "tvdb_fixture",
    "anilist": "anilist_fixture",
    # trakt / rss 没有 fixture → 跳过(mock 模式下 --source trakt 会自动 drop)
}


__all__ = [
    "ContentPipeline",
    "FixtureSource",
    "TVDBFixtureSource",
    "AniListFixtureSource",
    "MOCK_SOURCE_MAPPING",
    "RunResult",
]
