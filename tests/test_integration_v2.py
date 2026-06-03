"""CineRadar 集成 v2 测试 — Phase 2 整合后的端到端验证。

覆盖矩阵
--------

1. **多源 + 多 notifier 端到端**:三个 fixture source(TMDB + TVDB + AniList)
   同时跑,两个 notifier(``_silent_v2_a`` + ``_silent_v2_b``)接收;验证
   ``RunResult`` 的聚合数字、``per_source`` 明细、``content_notified`` 表行数。
2. **订阅规则实际过滤**:配 ``en-new-tv`` 规则(US/GB + min_rating 8.0),
   只让 Breaking Bad / Severance 通过;Dark(DE)和 Frieren(2023)被过滤。
3. **跨类型统一 pipeline**:同时处理 movie / tv / anime 三种 Content,
   用 ``type`` 字段验证去重键不冲突。
4. **mock 模式全链路**:用 ``FixtureSource`` / ``TVDBFixtureSource`` /
   ``AniListFixtureSource`` 跑完整 fetch → dedup → filter → notify,
   不依赖任何外部 API。
5. **Trakt 占位**:``TraktSource().fetch()`` 返回空列表 + 打 warning,
   pipeline 不会因此崩溃。
6. **CLI 端到端**:用 ``click.testing.CliRunner`` 跑
   ``run-once --source all --notifier console --mock-data``,
   验证 exit code + 关键输出片段。
7. **RunResult 聚合**:多源时 ``fetched`` / ``new`` 等数字 = 各 source 之和,
   且 ``per_source`` 字典的 key = 各 source 的注册名。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from click.testing import CliRunner
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from cineradar.cli import main as cli_main
from cineradar.db_models import Base, Content, ContentNotified
from cineradar.dedup import Deduplicator
from cineradar.notifiers.base import NotifierBase, register_notifier
from cineradar.pipeline import (
    AniListFixtureSource,
    ContentPipeline,
    FixtureSource,
    TVDBFixtureSource,
)
from cineradar.sources.base import SourceBase
from cineradar.sources.trakt import TraktSource
from cineradar.subscriptions import (
    SubscriptionEngine,
    SubscriptionRule,
    load_rules,
)

# ============================================================
# Test infrastructure
# ============================================================


# ---- Stubs ----


class _SilentV2(NotifierBase):
    """``name`` 唯一,避免和 test_integration_mvp 的 _silent 冲突。"""

    name = "_silent_v2_a"

    def __init__(self) -> None:
        super().__init__(None)
        self.sent: list[tuple[int, str, str]] = []  # (id, type, title)
        self.send_calls = 0

    async def send(self, content: Content) -> bool:
        self.send_calls += 1
        self.sent.append((content.id or 0, content.type or "?", content.title or ""))
        return True


class _SilentV2B(NotifierBase):
    name = "_silent_v2_b"

    def __init__(self) -> None:
        super().__init__(None)
        self.sent: list[tuple[int, str, str]] = []
        self.send_calls = 0

    async def send(self, content: Content) -> bool:
        self.send_calls += 1
        self.sent.append((content.id or 0, content.type or "?", content.title or ""))
        return True


class _FailingV2(NotifierBase):
    """故意失败的 notifier,验证错误隔离在多 notifier 场景下生效。"""

    name = "_failing_v2"

    def __init__(self) -> None:
        super().__init__(None)
        self.send_calls = 0

    async def send(self, content: Content) -> bool:
        self.send_calls += 1
        return False


register_notifier(_SilentV2)
register_notifier(_SilentV2B)
register_notifier(_FailingV2)


# ---- Fixtures ----


@pytest_asyncio.fixture
async def v2_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """in-memory SQLite,表全建。"""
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
def tmdb_fixture() -> FixtureSource:
    return FixtureSource()


@pytest.fixture
def tvdb_fixture() -> TVDBFixtureSource:
    return TVDBFixtureSource()


@pytest.fixture
def anilist_fixture() -> AniListFixtureSource:
    return AniListFixtureSource()


@pytest.fixture
def v2_pipeline_factory(
    v2_session_factory: async_sessionmaker[AsyncSession],
):
    """返回 (sources, notifiers, dedup, factory) 的工厂。

    默认从 ``config/subscriptions.yaml`` 加载订阅引擎(模拟生产配置);
    传 ``subscription_engine=None`` 或 ``subscription_engine=False`` 可关闭。
    """

    def _make(
        sources: list[SourceBase],
        notifiers: list[NotifierBase],
        *,
        subscription_engine: SubscriptionEngine | None | bool = True,
    ) -> dict[str, Any]:
        # True = 用默认配置;None 或 False = 关闭
        if subscription_engine is True:
            rules = load_rules("config/subscriptions.yaml")
            sub_engine: SubscriptionEngine | None = SubscriptionEngine(rules=rules)
        elif subscription_engine is False:
            sub_engine = None
        else:
            sub_engine = subscription_engine
        return {
            "sources": sources,
            "notifiers": notifiers,
            "deduplicator": Deduplicator(v2_session_factory),
            "db_session_factory": v2_session_factory,
            "subscription_engine": sub_engine,
        }

    return _make


# ============================================================
# 1. 多源 + 多 notifier 端到端
# ============================================================


class TestMultiSourceMultiNotifier:
    """三个 fixture source + 两个 notifier 同时跑。"""

    pytestmark = pytest.mark.asyncio

    async def test_three_sources_two_notifiers_full_run(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        v2_pipeline_factory: Any,
        tmdb_fixture: FixtureSource,
        tvdb_fixture: TVDBFixtureSource,
        anilist_fixture: AniListFixtureSource,
    ) -> None:
        notifier_a = _SilentV2()
        notifier_b = _SilentV2B()
        pipeline = ContentPipeline(
            **v2_pipeline_factory(
                [tmdb_fixture, tvdb_fixture, anilist_fixture],
                [notifier_a, notifier_b],
            )
        )
        result = await pipeline.run()

        # ---- 聚合数字 ----
        # TMDB: 8 fetched (id=603 重复) → 7 new + 1 dedup
        # TVDB: 3 fetched → 3 new
        # AniList: 3 fetched → 3 new
        # 总: 14 fetched, 13 new, 1 deduplicated
        assert result.fetched == 14
        assert result.new == 13
        assert result.deduplicated == 1
        # 订阅规则在 config/subscriptions.yaml 里:
        #   - en-new-tv  → US/GB + min_rating 8.0 → Breaking Bad / Severance 通过
        #   - jp-kr-anime → JP/KR + year_min 2024 → Dandadan / Re:Zero 通过,
        #     Frieren (2023) 被 year_min 过滤
        #   - cn-hot-movies → CN + year_min 2024 → 所有 TMDB (en + pre-2024) 不通过
        # 通过: 2 (TVDB) + 2 (AniList) = 4 unique content
        # notified = content × notifier = 4 × 2 = 8
        assert result.filtered == 9  # 13 - 4
        assert result.notified == 8
        assert result.failed == 0
        assert result.errors == []

        # ---- per_source 明细 ----
        assert set(result.per_source.keys()) == {
            "tmdb_fixture",
            "tvdb_fixture",
            "anilist_fixture",
        }
        assert result.per_source["tmdb_fixture"].fetched == 8
        assert result.per_source["tmdb_fixture"].new == 7
        assert result.per_source["tmdb_fixture"].deduplicated == 1
        assert result.per_source["tvdb_fixture"].new == 3
        assert result.per_source["anilist_fixture"].new == 3

        # ---- Notifier A 收到 4 条(content 类型混合 tv + anime)----
        assert notifier_a.send_calls == 4
        # 按 type 分组,确认是 mixed
        types = {t for _, t, _ in notifier_a.sent}
        # 不应该有 movie 因为 TMDB 全部被过滤
        assert types == {"tv", "anime"}

        # ---- Notifier B 也收到 4 条 ----
        assert notifier_b.send_calls == 4

        # ---- content 表:7 + 3 + 3 = 13 unique rows ----
        async with v2_session_factory() as session:
            total = (await session.execute(select(func.count()).select_from(Content))).scalar_one()
            assert total == 13

        # ---- content_notified 表:4 content × 2 notifier = 8 success rows ----
        async with v2_session_factory() as session:
            stmt = select(ContentNotified).where(ContentNotified.status == "success")
            rows = (await session.execute(stmt)).scalars().all()
            assert len(rows) == 8
            # 8 条 = 4 content × 2 notifier(每个 content 配 2 个 notifier 各 1 行)
            notifier_names = {r.notifier_name for r in rows}
            assert notifier_names == {"_silent_v2_a", "_silent_v2_b"}

    async def test_partial_failure_across_notifiers(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        v2_pipeline_factory: Any,
        tmdb_fixture: FixtureSource,
        tvdb_fixture: TVDBFixtureSource,
        anilist_fixture: AniListFixtureSource,
    ) -> None:
        """一个 notifier 全成功 + 一个全失败 → notified / failed 各算。"""
        ok_n = _SilentV2()
        fail_n = _FailingV2()
        pipeline = ContentPipeline(
            **v2_pipeline_factory(
                [tmdb_fixture, tvdb_fixture, anilist_fixture],
                [ok_n, fail_n],
            )
        )
        result = await pipeline.run()

        # 4 条通过订阅 → 每条 × 2 notifier = 8 send calls
        # ok_n 全 success(4 条 × 1 notifier = 4 notified); fail_n 全 failed(4 条 × 1 notifier = 4 failed)
        assert result.notified == 4
        assert result.failed == 4
        assert ok_n.send_calls == 4
        assert fail_n.send_calls == 4
        # DB 行数:8 (4 success + 4 failed)
        async with v2_session_factory() as session:
            success_n = (
                await session.execute(
                    select(func.count())
                    .select_from(ContentNotified)
                    .where(ContentNotified.status == "success")
                )
            ).scalar_one()
            failed_n = (
                await session.execute(
                    select(func.count())
                    .select_from(ContentNotified)
                    .where(ContentNotified.status == "failed")
                )
            ).scalar_one()
            assert success_n == 4
            assert failed_n == 4


# ============================================================
# 2. 订阅规则实际过滤
# ============================================================


class TestSubscriptionFilterIntegration:
    """订阅规则按 type / region / rating 实际过滤内容。"""

    pytestmark = pytest.mark.asyncio

    async def test_en_new_tv_only_lets_us_gb_high_rated_through(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        v2_pipeline_factory: Any,
        tvdb_fixture: TVDBFixtureSource,
    ) -> None:
        rule = SubscriptionRule(
            name="en-new-tv",
            type_filter=["tv"],
            regions=["US", "GB"],
            min_rating=8.0,
        )
        engine = SubscriptionEngine(rules=[rule])
        notifier = _SilentV2()
        pipeline = ContentPipeline(
            **v2_pipeline_factory([tvdb_fixture], [notifier], subscription_engine=engine)
        )
        result = await pipeline.run()

        # 3 条 TVDB:
        #   - Breaking Bad (US, 9.2)  ✓ pass
        #   - Severance   (US, 8.7)  ✓ pass
        #   - Dark        (DE, 9.0)  ✗ region filter
        assert result.fetched == 3
        assert result.new == 3
        assert result.filtered == 1
        assert result.notified == 2
        # 确认 2 条收到的就是 BB + Severance
        titles = sorted(t for _, _, t in notifier.sent)
        assert titles == ["Breaking Bad", "Severance"]

    async def test_jp_kr_anime_filters_by_year_min(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        v2_pipeline_factory: Any,
        anilist_fixture: AniListFixtureSource,
    ) -> None:
        rule = SubscriptionRule(
            name="jp-kr-anime",
            type_filter=["anime"],
            regions=["JP", "KR"],
            year_min=2024,
        )
        engine = SubscriptionEngine(rules=[rule])
        notifier = _SilentV2()
        pipeline = ContentPipeline(
            **v2_pipeline_factory([anilist_fixture], [notifier], subscription_engine=engine)
        )
        result = await pipeline.run()

        # 3 条 anime:
        #   - Dandadan   (JP, 2024)  ✓ pass
        #   - Re:Zero S3 (JP, 2024)  ✓ pass
        #   - Frieren    (JP, 2023)  ✗ year_min
        assert result.fetched == 3
        assert result.new == 3
        assert result.filtered == 1
        assert result.notified == 2
        titles = sorted(t for _, _, t in notifier.sent)
        assert "Dandadan" in titles
        assert "Re:ZERO -Starting Life in Another World- Season 3" in titles

    async def test_two_rules_in_parallel_each_filters_independently(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        v2_pipeline_factory: Any,
        tvdb_fixture: TVDBFixtureSource,
        anilist_fixture: AniListFixtureSource,
    ) -> None:
        """两个规则各自过滤;同一条内容可以命中多条规则(多规则 OR)。"""
        rules = [
            SubscriptionRule(
                name="us-tv",
                type_filter=["tv"],
                regions=["US"],
            ),
            SubscriptionRule(
                name="jp-anime-2024",
                type_filter=["anime"],
                regions=["JP"],
                year_min=2024,
            ),
        ]
        engine = SubscriptionEngine(rules=rules)
        notifier = _SilentV2()
        pipeline = ContentPipeline(
            **v2_pipeline_factory(
                [tvdb_fixture, anilist_fixture],
                [notifier],
                subscription_engine=engine,
            )
        )
        result = await pipeline.run()

        # TVDB: Breaking Bad(US) + Severance(US) pass; Dark(DE) filter
        # AniList: Dandadan(JP, 2024) + Re:Zero(JP, 2024) pass; Frieren(2023) filter
        assert result.fetched == 6
        assert result.new == 6
        assert result.filtered == 2  # 1 TVDB + 1 AniList
        assert result.notified == 4

    async def test_load_subscriptions_yaml(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        v2_pipeline_factory: Any,
        tmdb_fixture: FixtureSource,
        tvdb_fixture: TVDBFixtureSource,
        anilist_fixture: AniListFixtureSource,
    ) -> None:
        """从 ``config/subscriptions.yaml`` 直接加载 + 跑全量。"""
        rules = load_rules("config/subscriptions.yaml")
        engine = SubscriptionEngine(rules=rules)
        notifier = _SilentV2()
        pipeline = ContentPipeline(
            **v2_pipeline_factory(
                [tmdb_fixture, tvdb_fixture, anilist_fixture],
                [notifier],
                subscription_engine=engine,
            )
        )
        result = await pipeline.run()
        # 与 TestMultiSourceMultiNotifier.test_three_sources_two_notifiers_full_run
        # 的预期一致(用同一份 yaml)
        assert result.fetched == 14
        assert result.new == 13
        assert result.deduplicated == 1
        assert result.filtered == 9
        assert result.notified == 4


# ============================================================
# 3. 跨类型统一 pipeline
# ============================================================


class TestCrossTypeUnifiedPipeline:
    """movie / tv / anime 三种 Content 同时进 pipeline,验证 type 维度不冲突。"""

    pytestmark = pytest.mark.asyncio

    async def test_mixed_types_coexist_in_db(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        v2_pipeline_factory: Any,
        tmdb_fixture: FixtureSource,
        tvdb_fixture: TVDBFixtureSource,
        anilist_fixture: AniListFixtureSource,
    ) -> None:
        notifier = _SilentV2()
        pipeline = ContentPipeline(
            **v2_pipeline_factory(
                [tmdb_fixture, tvdb_fixture, anilist_fixture],
                [notifier],
            )
        )
        await pipeline.run()

        async with v2_session_factory() as session:
            # 每种类型都该有内容入库
            for t in ("movie", "tv", "anime"):
                cnt = (
                    await session.execute(
                        select(func.count()).select_from(Content).where(Content.type == t)
                    )
                ).scalar_one()
                assert cnt > 0, f"类型 {t!r} 应该至少有 1 条"

            # 跨源 ID 不串(tvdb_id 不会出现在 movie 上,anilist_id 不会在 tv 上)
            movie_with_tvdb = (
                await session.execute(
                    select(func.count())
                    .select_from(Content)
                    .where(Content.type == "movie", Content.tvdb_id.is_not(None))
                )
            ).scalar_one()
            assert movie_with_tvdb == 0
            tv_with_anilist = (
                await session.execute(
                    select(func.count())
                    .select_from(Content)
                    .where(Content.type == "tv", Content.anilist_id.is_not(None))
                )
            ).scalar_one()
            assert tv_with_anilist == 0

    async def test_per_source_breakdown_isolated(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        v2_pipeline_factory: Any,
        tmdb_fixture: FixtureSource,
        tvdb_fixture: TVDBFixtureSource,
        anilist_fixture: AniListFixtureSource,
    ) -> None:
        notifier = _SilentV2()
        pipeline = ContentPipeline(
            **v2_pipeline_factory(
                [tmdb_fixture, tvdb_fixture, anilist_fixture],
                [notifier],
            )
        )
        result = await pipeline.run()

        # 每个 source 各自统计 — 一个 source 的 dedup 不会让另一个的 new 变少
        # (DB 共享但签名不同;不同源 type 字段不同)
        tmdb = result.per_source["tmdb_fixture"]
        tvdb = result.per_source["tvdb_fixture"]
        ani = result.per_source["anilist_fixture"]

        # TMDB: 8 fetched → 7 new + 1 dedup(同 id 重复)
        assert tmdb.fetched == 8 and tmdb.new == 7 and tmdb.deduplicated == 1
        # TVDB: 3 new, 0 dedup
        assert tvdb.fetched == 3 and tvdb.new == 3 and tvdb.deduplicated == 0
        # AniList: 3 new, 0 dedup
        assert ani.fetched == 3 and ani.new == 3 and ani.deduplicated == 0


# ============================================================
# 4. Trakt 占位行为
# ============================================================


class TestTraktPlaceholder:
    """Trakt 源 v0.7 实装后契约:无 API key → 抛 SourceError,被 pipeline 隔离。

    旧版是占位实现(fetch 返回 [] + warning),新版要求真实凭据。
    在 test_integration_v2 的契约里:

    - 没 API key → TraktSource.fetch() 抛 SourceError,pipeline 把它记到
      ``result.per_source["trakt"].errors``,其他 source 继续。
    - 用 TraktFixtureSource → fetch 走 fixture,跟 TMDB / TVDB 的 fixture 一样。
    """

    pytestmark = pytest.mark.asyncio

    async def test_trakt_without_credentials_raises_source_error(self) -> None:
        """没设 TRAKT_CLIENT_ID / TRAKT_CLIENT_SECRET → fetch 抛 SourceError。

        跟 TMDB / TVDB 行为一致(无凭据显式报错,而不是静默返回空)。
        """
        from cineradar.exceptions import SourceError

        src = TraktSource()
        with pytest.raises(SourceError, match="Trakt 凭据|TRAKT_CLIENT_ID"):
            await src.fetch()

    async def test_trakt_source_in_pipeline_does_not_break(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        v2_pipeline_factory: Any,
        tvdb_fixture: TVDBFixtureSource,
    ) -> None:
        """Trakt + 真实 source 一起跑,Trakt 凭据缺失被 pipeline 隔离,其他 source 正常。"""
        trakt = TraktSource()  # 无 API key → 抛 SourceError
        notifier = _SilentV2()
        pipeline = ContentPipeline(**v2_pipeline_factory([trakt, tvdb_fixture], [notifier]))
        result = await pipeline.run()
        # TVDB fetched=3,Trakt 被隔离(进 errors)
        assert result.fetched == 3
        assert "trakt" in result.per_source
        # Trakt 失败:fetched=0,且 errors 列表非空(不再"静默跳过")
        assert result.per_source["trakt"].fetched == 0
        assert len(result.per_source["trakt"].errors) >= 1
        # TVDB 仍正常:fetched=3,errors 空
        assert result.per_source["tvdb_fixture"].fetched == 3
        assert result.per_source["tvdb_fixture"].errors == []


# ============================================================
# 5. Pipeline API:source= 与 sources= 兼容
# ============================================================


class TestPipelineAPI:
    """验证 ContentPipeline 同时接受旧式 ``source=`` 和新式 ``sources=``。"""

    pytestmark = pytest.mark.asyncio

    async def test_source_singular_still_works(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        tmdb_fixture: FixtureSource,
    ) -> None:
        """旧式 ``source=`` 单源调用仍然可用(向后兼容)。"""
        notifier = _SilentV2()
        pipeline = ContentPipeline(
            source=tmdb_fixture,
            notifiers=[notifier],
            deduplicator=Deduplicator(v2_session_factory),
            db_session_factory=v2_session_factory,
        )
        result = await pipeline.run()
        assert result.fetched == 8
        assert result.new == 7
        assert result.deduplicated == 1
        # per_source 应包含 source 名
        assert "tmdb_fixture" in result.per_source

    async def test_sources_plural_runs_multiple(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        tvdb_fixture: TVDBFixtureSource,
        anilist_fixture: AniListFixtureSource,
    ) -> None:
        notifier = _SilentV2()
        pipeline = ContentPipeline(
            sources=[tvdb_fixture, anilist_fixture],
            notifiers=[notifier],
            deduplicator=Deduplicator(v2_session_factory),
            db_session_factory=v2_session_factory,
        )
        result = await pipeline.run()
        assert result.fetched == 6
        assert result.new == 6
        assert set(result.per_source.keys()) == {"tvdb_fixture", "anilist_fixture"}

    async def test_duplicate_source_name_deduped(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        tmdb_fixture: FixtureSource,
    ) -> None:
        """同名 source 传两次 → 只跑一次(fetched 不翻倍)。"""
        notifier = _SilentV2()
        pipeline = ContentPipeline(
            sources=[tmdb_fixture, tmdb_fixture],  # 故意重复
            notifiers=[notifier],
            deduplicator=Deduplicator(v2_session_factory),
            db_session_factory=v2_session_factory,
        )
        result = await pipeline.run()
        assert result.fetched == 8  # 没翻倍成 16
        assert result.new == 7

    async def test_no_source_raises(self) -> None:
        """不传 source 也不传 sources → ValueError。"""
        with pytest.raises(ValueError, match="至少需要一个 source"):
            ContentPipeline(
                notifiers=[],
                deduplicator=Deduplicator,  # type: ignore[arg-type]
                db_session_factory=None,  # type: ignore[arg-type]
            )

    async def test_source_names_property(
        self,
        tmdb_fixture: FixtureSource,
        tvdb_fixture: TVDBFixtureSource,
    ) -> None:
        pipeline = ContentPipeline(
            sources=[tmdb_fixture, tvdb_fixture],
            notifiers=[],
            deduplicator=MagicMock(),  # type: ignore[arg-type]
            db_session_factory=MagicMock(),  # type: ignore[arg-type]
        )
        assert pipeline.source_names == ["tmdb_fixture", "tvdb_fixture"]


# ============================================================
# 6. CLI 端到端(mock 模式)
# ============================================================


class TestCLIIntegration:
    """``click.testing.CliRunner`` 跑 run-once 全链路,验证 exit code + 输出。"""

    def test_run_once_source_all_mock_console_succeeds(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--source all --notifier console --mock-data`` 完整跑通。

        P1#6 之后:default.yaml 的 ``trakt.enabled=false`` / ``rss.enabled=false``
        让 ``--source all`` 默认不展开 trakt / rss(避免无 key 时报 exit 2 的痛点);
        真正跑的还是 tmdb / tvdb / anilist 三个 fixture。
        """
        # 临时切到项目根目录 + 用临时 DB 避免污染
        monkeypatch.chdir("E:/AI/CineRadar")
        # 用临时 DB URL,让 .env / 既有 config 不会写入项目目录的 data/cineradar.db
        db_path = tmp_path / "cli_test.db"
        monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")

        runner = CliRunner()
        result = runner.invoke(
            cli_main,
            [
                "run-once",
                "--source",
                "all",
                "--notifier",
                "console",
                "--mock-data",
            ],
        )

        # exit 0 表示全部成功
        assert result.exit_code == 0, (
            f"CLI 退出码 {result.exit_code},输出:\n{result.output}\nstderr: {result.exception}"
        )
        # 输出应包含 per-source breakdown
        assert "Pipeline result:" in result.output
        assert "Per-source breakdown:" in result.output
        assert "tmdb_fixture" in result.output
        assert "tvdb_fixture" in result.output
        assert "anilist_fixture" in result.output
        # P1#6 后:trakt.enabled=false (default) → --source all 不展开 trakt,
        # 所以输出里**不**该有 trakt fixture(无 key 时自动跳过,WARN 也没了)
        assert "trakt_fixture" not in result.output
        assert "rss_fixture" not in result.output

    def test_run_once_explicit_multi_source(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--source tmdb --source tvdb --source anilist``(显式多源)也行。"""
        monkeypatch.chdir("E:/AI/CineRadar")
        db_path = tmp_path / "cli_explicit.db"
        monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")

        runner = CliRunner()
        result = runner.invoke(
            cli_main,
            [
                "run-once",
                "--source",
                "tmdb",
                "--source",
                "tvdb",
                "--source",
                "anilist",
                "--notifier",
                "console",
                "--mock-data",
            ],
        )
        assert result.exit_code == 0
        # 三个 fixture 都在
        assert "tmdb_fixture" in result.output
        assert "tvdb_fixture" in result.output
        assert "anilist_fixture" in result.output

    def test_run_once_unknown_source_fails(self) -> None:
        """未知 source 名 → 退出码 2 + 错误信息(非 mock 模式,触发注册表校验)。"""
        runner = CliRunner()
        result = runner.invoke(
            cli_main,
            [
                "run-once",
                "--source",
                "this_source_does_not_exist",
                "--notifier",
                "console",
            ],
        )
        assert result.exit_code == 2
        assert "未知数据源" in result.output or "SourceError" in result.output


# ============================================================
# 7. 跨 source 第二次跑(可重入)
# ============================================================


class TestMultiSourceIdempotency:
    """多源第二次跑应该是 no-op(全部 dedup + 24h 通知窗口)。"""

    pytestmark = pytest.mark.asyncio

    async def test_second_run_is_no_op(
        self,
        v2_session_factory: async_sessionmaker[AsyncSession],
        v2_pipeline_factory: Any,
        tmdb_fixture: FixtureSource,
        tvdb_fixture: TVDBFixtureSource,
        anilist_fixture: AniListFixtureSource,
    ) -> None:
        # 第一次
        notifier1 = _SilentV2()
        pl1 = ContentPipeline(
            **v2_pipeline_factory(
                [tmdb_fixture, tvdb_fixture, anilist_fixture],
                [notifier1],
            )
        )
        await pl1.run()

        # 第二次(用全新 notifier 观察)
        notifier2 = _SilentV2()
        pl2 = ContentPipeline(
            **v2_pipeline_factory(
                [tmdb_fixture, tvdb_fixture, anilist_fixture],
                [notifier2],
            )
        )
        result2 = await pl2.run()

        assert result2.fetched == 14
        assert result2.new == 0
        assert result2.deduplicated == 14
        # 全部在 24h 窗口内被同渠道通知过 → notifier 不被调用
        assert result2.notified == 0
        assert notifier2.send_calls == 0


# ============================================================
# 8. Fixtures 内容存在性(防止 fixture 文件被误删)
# ============================================================


class TestFixtureFiles:
    """直接验证 3 个 fixture JSON 文件存在且可解析。"""

    def test_tmdb_fixture_has_expected_movies(self) -> None:
        path = "src/cineradar/fixtures/tmdb_movies.json"
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        assert "results" in data
        assert len(data["results"]) >= 7  # 至少 7 条 unique

    def test_tvdb_fixture_has_three_series(self) -> None:
        path = "src/cineradar/fixtures/tvdb_shows.json"
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        assert "series" in data
        assert len(data["series"]) >= 2  # 至少 2 条
        assert len(data["series"]) <= 5  # 不超过 5 条
        # 至少 1 条 US 系列用于 en-new-tv 规则
        us_series = [s for s in data["series"] if s.get("origin_country") == ["US"]]
        assert len(us_series) >= 1
        # 至少 1 条非 US/GB(用于被 region 规则过滤)
        non_us_gb = [
            s for s in data["series"] if s.get("origin_country") not in (["US"], ["GB"], None)
        ]
        assert len(non_us_gb) >= 1

    def test_anilist_fixture_has_three_anime(self) -> None:
        path = "src/cineradar/fixtures/anilist_anime.json"
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        assert "media" in data
        assert len(data["media"]) >= 2
        assert len(data["media"]) <= 5
        # 至少 1 条 2024+(用于通过 year_min=2024 规则)
        year_2024_plus = [
            m for m in data["media"] if (m.get("startDate") or {}).get("year", 0) >= 2024
        ]
        assert len(year_2024_plus) >= 1
        # 至少 1 条 < 2024(用于被 year_min 过滤)
        year_below_2024 = [
            m for m in data["media"] if (m.get("startDate") or {}).get("year", 9999) < 2024
        ]
        assert len(year_below_2024) >= 1


# ============================================================
# Helpers
# ============================================================


class MagicMock:  # noqa: N801  测试用
    """极简 MagicMock,避免引入 unittest.mock 依赖。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass
