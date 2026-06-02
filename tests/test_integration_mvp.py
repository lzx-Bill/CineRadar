"""CineRadar 端到端集成测试(MVP)。

验证 ``ContentPipeline`` 在真实 SQLite + fixture 数据下的行为:

1. **端到端 happy path**: fixture → pipeline.run() → 验证 RunResult 数字 +
   content 表新增 + content_notified 写入。
2. **去重(可重入)**:同一 fixture 跑两次,第二次应该 new=0, notified=0。
3. **异常隔离**:source.fetch 抛错时,pipeline 不崩溃,RunResult 给出干净结果,
   且没有任何 notifier.send 被调用。

注:fixture 文件在 ``src/cineradar/fixtures/tmdb_movies.json``,包含
8 条(其中 id=603 出现两次,模拟跨端点重复,用于触发 Deduplicator 合并)。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from cineradar.db_models import Base, Content, ContentNotified
from cineradar.dedup import Deduplicator
from cineradar.exceptions import SourceError
from cineradar.notifiers.base import NotifierBase, register_notifier
from cineradar.pipeline import ContentPipeline, FixtureSource, RunResult
from cineradar.sources.base import SourceBase, register_source


# ============================================================
# Test infrastructure
# ============================================================


# ---- Stubs ----


class _SilentNotifier(NotifierBase):
    """返回 True 的占位 notifier,记录每次 send 的 content 引用。"""

    name = "_silent"

    def __init__(self) -> None:
        super().__init__(None)
        self.sent: list[int] = []  # content.id 序列
        self.send_calls = 0
        # 直接 mock 掉底层 httpx 依赖 — 这里我们只关心 pipeline 行为
        self._send_result = True

    async def send(self, content: Content) -> bool:
        self.send_calls += 1
        self.sent.append(content.id or 0)
        return self._send_result


class _FailingNotifier(NotifierBase):
    """永远抛异常的 notifier,用于测试异常隔离。"""

    name = "_failing"

    def __init__(self) -> None:
        super().__init__(None)
        self.send_calls = 0

    async def send(self, content: Content) -> bool:
        self.send_calls += 1
        raise RuntimeError("simulated notifier crash")


class _FailingSource(SourceBase):
    """总是抛 SourceError 的 source。"""

    name = "_failing"

    def __init__(self) -> None:
        super().__init__(None)
        self.fetch_calls = 0

    async def fetch(self) -> list[Content]:
        self.fetch_calls += 1
        raise SourceError("simulated source crash")


# 把 stubs 注册到全局(避免新 Pipeline 构造时找不到)
register_notifier(_SilentNotifier)
register_notifier(_FailingNotifier)
register_source(_FailingSource)


# ---- Fixtures ----


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """in-memory SQLite 异步 session 工厂。"""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        future=True,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def fixture_source() -> FixtureSource:
    """读 fixture JSON 的 source。"""
    return FixtureSource()


@pytest.fixture
def silent_notifier() -> _SilentNotifier:
    return _SilentNotifier()


@pytest.fixture
def pipeline_components(
    session_factory: async_sessionmaker[AsyncSession],
    fixture_source: FixtureSource,
    silent_notifier: _SilentNotifier,
) -> dict[str, Any]:
    """拼装好一个 ContentPipeline。"""
    dedup = Deduplicator(session_factory)
    return {
        "source": fixture_source,
        "notifiers": [silent_notifier],
        "deduplicator": dedup,
        "db_session_factory": session_factory,
    }


# ============================================================
# 1. 端到端 happy path
# ============================================================


class TestEndToEndHappyPath:
    """fixture → pipeline.run() → 验证 RunResult + 持久化。"""

    pytestmark = pytest.mark.asyncio

    async def test_first_run_dedups_duplicate_and_notifies(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        pipeline_components: dict[str, Any],
        silent_notifier: _SilentNotifier,
    ) -> None:
        # 构造 pipeline(不共享 silent_notifier 状态时重新拿一份)
        pipeline = ContentPipeline(**pipeline_components)
        # 用未注册过的 notifier 实例(避免不同 test 互相干扰)
        fresh_notifier = _SilentNotifier()
        pipeline._notifiers = [fresh_notifier]

        result = await pipeline.run()

        # ---- RunResult 数字 ----
        assert isinstance(result, RunResult)
        assert result.fetched == 8  # fixture 里 8 条 record
        # fixture 含 7 个不同 id(603 出现两次,其它 6 个唯一)
        # → new=7(其中 id=603 的第二次是 merge,算 deduplicated)
        # 实际上看 Deduplicator:同 signature 视为已存在,second time 算 is_new=False
        # 第一次的 603 算 new,第二次的 603 算 deduplicated
        assert result.new == 7
        assert result.deduplicated == 1
        assert result.notified == 7  # 7 条新内容各被 notifier.send 1 次
        assert result.failed == 0
        assert result.errors == []

        # ---- Notifier 收到 7 条 ----
        assert fresh_notifier.send_calls == 7
        assert len(fresh_notifier.sent) == 7

        # ---- content 表应有 7 条 ----
        async with session_factory() as session:
            count = (
                await session.execute(select(func.count()).select_from(Content))
            ).scalar_one()
            assert count == 7

        # ---- content_notified 表应有 7 条 success 记录 ----
        async with session_factory() as session:
            stmt = select(ContentNotified).where(
                ContentNotified.notifier_name == "_silent",
                ContentNotified.status == "success",
            )
            rows = (await session.execute(stmt)).scalars().all()
            assert len(rows) == 7
            # 每个 content_id 恰好一条 success 记录
            content_ids = {r.content_id for r in rows}
            assert len(content_ids) == 7

    async def test_runresult_table_format(
        self, pipeline_components: dict[str, Any]
    ) -> None:
        result = RunResult(fetched=10, new=8, deduplicated=2, notified=8, failed=0)
        out = result.to_table()
        # 表格是 left-aligned 多列宽填充,检查子串即可
        assert "fetched" in out and "10" in out
        assert "new" in out and "8" in out
        assert "deduplicated" in out and "2" in out
        assert "notified" in out
        assert "failed" in out and "0" in out
        assert "Pipeline result:" in out

    async def test_runresult_with_errors(
        self, pipeline_components: dict[str, Any]
    ) -> None:
        result = RunResult(errors=["source failed"])
        out = result.to_table()
        assert "Errors (1):" in out
        assert "source failed" in out


# ============================================================
# 2. 去重 / 可重入
# ============================================================


class TestIdempotency:
    """同一 fixture 跑两次,第二次应当什么都不发。"""

    pytestmark = pytest.mark.asyncio

    async def test_second_run_is_no_op(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        pipeline_components: dict[str, Any],
    ) -> None:
        # 第一次
        pipeline = ContentPipeline(**pipeline_components)
        first = _SilentNotifier()
        pipeline._notifiers = [first]
        first_result = await pipeline.run()
        assert first_result.new == 7
        assert first_result.notified == 7

        # 第二次(同 pipeline 实例,但用全新的 notifier 来观察)
        pipeline2 = ContentPipeline(**pipeline_components)
        second = _SilentNotifier()
        pipeline2._notifiers = [second]
        second_result = await pipeline2.run()

        # 全部内容已存在 → 全是 deduplicated
        assert second_result.fetched == 8
        assert second_result.new == 0
        assert second_result.deduplicated == 8
        # 全部在 24h 窗口内被同渠道通知过 → notifier 不被调用
        assert second_result.notified == 0
        assert second_result.failed == 0
        assert second_result.errors == []
        assert second.send_calls == 0

    async def test_third_run_still_no_op(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        pipeline_components: dict[str, Any],
    ) -> None:
        # 跑两次 → 第二次空;跑三次 → 第三次也空
        for i in range(3):
            pl = ContentPipeline(**pipeline_components)
            n = _SilentNotifier()
            pl._notifiers = [n]
            result = await pl.run()
            if i == 0:
                assert result.new == 7
            else:
                assert result.new == 0
                assert result.notified == 0
                assert n.send_calls == 0


# ============================================================
# 3. 异常隔离
# ============================================================


class TestExceptionIsolation:
    """source.fetch 失败时,pipeline 不应崩溃,notifier 不应被调用。"""

    pytestmark = pytest.mark.asyncio

    async def test_source_failure_does_not_crash(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        failing_src = _FailingSource()
        silent = _SilentNotifier()
        dedup = Deduplicator(session_factory)
        pipeline = ContentPipeline(
            source=failing_src,
            notifiers=[silent],
            deduplicator=dedup,
            db_session_factory=session_factory,
        )
        result = await pipeline.run()

        # 全零 + 错误记录
        assert result.fetched == 0
        assert result.new == 0
        assert result.deduplicated == 0
        assert result.notified == 0
        assert result.failed == 0
        assert len(result.errors) >= 1
        assert "simulated source crash" in result.errors[0]
        # notifier 完全没被调用
        assert silent.send_calls == 0
        # source.fetch 至少被调用 1 次
        assert failing_src.fetch_calls == 1
        # DB 仍然是空的
        async with session_factory() as session:
            count = (
                await session.execute(select(func.count()).select_from(Content))
            ).scalar_one()
            assert count == 0

    async def test_notifier_raised_is_caught_and_recorded(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        pipeline_components: dict[str, Any],
    ) -> None:
        """notifier.send 抛错时,pipeline 不崩溃,记 failed。"""
        pipeline = ContentPipeline(**pipeline_components)
        # 把 silent notifier 替换成会抛错的
        failing_n = _FailingNotifier()
        pipeline._notifiers = [failing_n]

        result = await pipeline.run()

        # 7 条都被尝试发送,但全部失败
        assert result.fetched == 8
        assert result.new == 7
        assert result.notified == 0
        assert result.failed == 7
        # notifier 仍然被调用(异常隔离的目的是不要让一个 notifier 崩整个 pipeline)
        assert failing_n.send_calls == 7
        # 错误被记录
        async with session_factory() as session:
            stmt = select(ContentNotified).where(
                ContentNotified.notifier_name == "_failing",
                ContentNotified.status == "failed",
            )
            rows = (await session.execute(stmt)).scalars().all()
            assert len(rows) == 7

    async def test_partial_failure_keeps_pipeline_running(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        pipeline_components: dict[str, Any],
    ) -> None:
        """多 notifier 时,一个失败不影响另一个。"""
        # 让 silent notifier 返回 True,failing notifier 抛异常
        pipeline = ContentPipeline(**pipeline_components)
        ok_n = _SilentNotifier()
        fail_n = _FailingNotifier()
        pipeline._notifiers = [ok_n, fail_n]

        result = await pipeline.run()

        # 7 条新内容 × 2 notifier = 14 次 send
        # ok_n 全部 success(7 notified),fail_n 全部 failed(7 failed)
        assert result.fetched == 8
        assert result.new == 7
        assert result.notified == 7
        assert result.failed == 7
        assert ok_n.send_calls == 7
        assert fail_n.send_calls == 7
        # DB 中两种状态的记录都有
        async with session_factory() as session:
            total = (
                await session.execute(select(func.count()).select_from(ContentNotified))
            ).scalar_one()
            assert total == 14


# ============================================================
# 4. 通知去重窗口
# ============================================================


class TestNotifyDedupWindow:
    """自定义 notify_dedup_hours 的行为。"""

    pytestmark = pytest.mark.asyncio

    async def test_within_window_skips_recent_success(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        pipeline_components: dict[str, Any],
    ) -> None:
        # 第一次
        pl1 = ContentPipeline(**pipeline_components)
        n1 = _SilentNotifier()
        pl1._notifiers = [n1]
        r1 = await pl1.run()
        assert r1.notified == 7

        # 第二次(同窗口内)
        pl2 = ContentPipeline(**pipeline_components)
        n2 = _SilentNotifier()
        pl2._notifiers = [n2]
        r2 = await pl2.run()
        assert r2.notified == 0
        assert n2.send_calls == 0

    async def test_backdated_notification_falls_outside_window(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        pipeline_components: dict[str, Any],
    ) -> None:
        """把已有 content_notified 记录的 notified_at 手动改成 25 小时前,
        第二次 run 时应当"认为这些条已不在 24h 窗口内",重新入库 → 重新通知。

        注:由于 is_new 的过滤(只在 is_new=True 时才检查窗口),第二次 run
        全部内容会走 deduplicated 分支,而不会再入 is_new=True 队列。
        这反映了"通知去重"与"内容去重"两个独立维度的设计。
        因此本测试仅校验:"历史通知的 25h ago 时间戳不会被窗口命中"。
        """
        # 第一次正常跑,落 7 条 content + 7 条 content_notified
        pl1 = ContentPipeline(**pipeline_components)
        n1 = _SilentNotifier()
        pl1._notifiers = [n1]
        r1 = await pl1.run()
        assert r1.notified == 7

        # 把所有 notified_at 改到 25 小时前
        from datetime import datetime, timedelta

        backdated = datetime.utcnow() - timedelta(hours=25)
        async with session_factory() as session:
            for row in (
                await session.execute(select(ContentNotified))
            ).scalars():
                row.notified_at = backdated
            await session.commit()

        # 直接校验查询逻辑:窗口内应找不到任何 success
        pl2 = ContentPipeline(**pipeline_components)
        any_recent = await pl2._find_recent_success(
            content_id=1, within_hours=24
        )
        assert any_recent is False  # 25h 前的不在 24h 窗口内


# ============================================================
# 5. FixtureSource 单独验证
# ============================================================


class TestFixtureSource:
    """直接验证 FixtureSource 能从 JSON 文件读到 8 条 Content。"""

    pytestmark = pytest.mark.asyncio

    async def test_fixture_loads_8_records(self) -> None:
        src = FixtureSource()
        contents = await src.fetch()
        assert len(contents) == 8
        # 验证字段映射
        c = next(c for c in contents if c.tmdb_id == 27205)
        assert c.title == "盗梦空间"
        assert c.original_title == "Inception"
        assert c.year == 2010
        assert c.vote_average == 8.4
        assert c.source == "tmdb"
        assert c.external_id == "27205"

    async def test_fixture_has_cross_record_duplicate(self) -> None:
        """id=603 在 fixture 里出现两次,测试 dedup 能力。"""
        src = FixtureSource()
        contents = await src.fetch()
        matrix_records = [c for c in contents if c.tmdb_id == 603]
        assert len(matrix_records) == 2
        # 但外部 ID 和 source 相同 → Deduplicator 会识别为同一
        assert all(c.external_id == "603" for c in matrix_records)
        # 内容字段不同(overview 长度 / vote_average),触发 merge
        assert matrix_records[0].overview != matrix_records[1].overview
        # vote_average 一个 7.5 一个 8.7
        votes = {c.vote_average for c in matrix_records}
        assert votes == {7.5, 8.7}
