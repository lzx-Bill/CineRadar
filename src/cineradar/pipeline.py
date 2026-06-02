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

流水线
------
1. :meth:`ContentPipeline.run` 调用 :meth:`source.fetch` 拉取原始内容列表。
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
        source=TMDBMovieSource(),
        notifiers=[TelegramNotifier()],
        deduplicator=Deduplicator(session_factory),
        db_session_factory=session_factory,
        subscription_engine=SubscriptionEngine.from_config_file("config/subscriptions.yaml"),
    )
    result = await pipeline.run()
    print(result)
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
    """

    fetched: int = 0
    new: int = 0
    deduplicated: int = 0
    filtered: int = 0
    notified: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        return (
            f"RunResult(fetched={self.fetched} new={self.new} "
            f"deduplicated={self.deduplicated} filtered={self.filtered} "
            f"notified={self.notified} failed={self.failed} "
            f"errors={len(self.errors)})"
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
    """端到端内容流水线:数据源 → 去重 → 订阅过滤 → 通知 → 持久化。"""

    # 通知去重窗口:同一 (content, notifier) 在此窗口内只发一次(默认 24h)
    DEFAULT_NOTIFY_DEDUP_HOURS: ClassVar[int] = 24

    def __init__(
        self,
        source: SourceBase,
        notifiers: Sequence[NotifierBase],
        deduplicator: Deduplicator,
        db_session_factory: async_sessionmaker[AsyncSession],
        *,
        notify_dedup_hours: int | None = None,
        subscription_engine: SubscriptionEngine | None = None,
    ) -> None:
        self._source = source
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

    # ------------------------------------------------------------------
    # 公开入口
    # ------------------------------------------------------------------

    async def run(self) -> RunResult:
        """执行一次完整的 fetch → dedup → notify 流水线。"""
        result = RunResult()

        # 1. 拉取
        try:
            contents = await self._source.fetch()
        except Exception as e:  # noqa: BLE001
            # source.fetch 失败时,本轮没内容可处理,直接返回
            msg = f"source.fetch 失败: {e}"
            _log.error("pipeline.source_failed", error=str(e))
            result.errors.append(msg)
            return result

        result.fetched = len(contents)
        if not contents:
            _log.info("pipeline.empty_fetch")
            return result

        # 2. 去重 / 入库
        #   upsert 抛错时单条记 error,继续后面的内容
        #   只把 is_new=True 的内容送进 to_notify;is_new=False 表示这条
        #   内容之前已经在 DB 里(可能是上次 run 拉到的,也可能是本次 fetch
        #   里重复条目),不需要再发通知。
        upserted: list[tuple[Content, bool]] = []
        new_candidates: list[Content] = []  # 仅 is_new=True 的内容
        for content in contents:
            try:
                saved, created = await self._dedup.upsert(content)
            except Exception as e:  # noqa: BLE001
                msg = f"dedup.upsert 失败 ({getattr(content, 'title', '?')!r}): {e}"
                _log.error("pipeline.upsert_failed", error=str(e), title=content.title)
                result.errors.append(msg)
                continue
            upserted.append((saved, created))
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

        _log.info(
            "pipeline.done",
            fetched=result.fetched,
            new=result.new,
            deduplicated=result.deduplicated,
            filtered=result.filtered,
            notified=result.notified,
            failed=result.failed,
        )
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

    name: str = "tmdb_fixture"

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


# 显式注册到全局表,CLI 可通过 ``--source tmdb_fixture`` 拉取 fixture
from cineradar.sources.base import register_source  # noqa: E402

register_source(FixtureSource)


__all__ = [
    "ContentPipeline",
    "FixtureSource",
    "RunResult",
]
