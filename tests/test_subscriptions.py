"""CineRadar 订阅规则与关键词过滤测试。

覆盖矩阵
--------

1. :class:`SubscriptionRule` 构造 / 序列化
2. :class:`SubscriptionEngine.match` 单条规则的每一种过滤维度
3. 多规则组合 + filter_contents 批量
4. YAML / JSON 加载 + 错误恢复
5. 与 :class:`ContentPipeline` 的端到端集成
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from cineradar.db_models import Base, Content, ContentNotified
from cineradar.dedup import Deduplicator
from cineradar.notifiers.base import NotifierBase
from cineradar.pipeline import ContentPipeline
from cineradar.sources.base import SourceBase
from cineradar.subscriptions import (
    SubscriptionEngine,
    SubscriptionRule,
    load_rules,
    save_rules,
)

# ============================================================
# 测试夹具 / helper
# ============================================================


def _make_content(
    *,
    title: str = "Sample",
    original_title: str | None = None,
    type: str = "movie",  # noqa: A002  与 ORM 字段同名
    year: int | None = 2024,
    overview: str | None = None,
    vote_average: float | None = None,
    genres: list[Any] | None = None,
    raw_data: dict[str, Any] | None = None,
    source: str = "tmdb",
    external_id: str = "1",
) -> Content:
    """构造一个测试用 :class:`Content`(不写库,字段全在内存里)。"""
    return Content(
        source=source,
        external_id=external_id,
        type=type,
        title=title,
        original_title=original_title,
        year=year,
        overview=overview,
        vote_average=vote_average,
        genres=genres,
        raw_data=raw_data or {},
    )


# ============================================================
# 1. SubscriptionRule 构造 / 序列化
# ============================================================


class TestSubscriptionRuleDataclass:
    def test_minimal_construction(self) -> None:
        r = SubscriptionRule(name="r1")
        # 全部默认值
        assert r.name == "r1"
        assert r.enabled is True
        assert r.type_filter is None
        assert r.regions is None
        assert r.genres is None
        assert r.keywords_include == []
        assert r.keywords_exclude == []
        assert r.min_rating is None
        assert r.year_min is None
        assert r.year_max is None
        assert r.notifiers == []

    def test_to_dict_roundtrip(self) -> None:
        r = SubscriptionRule(
            name="hot-movies",
            type_filter=["movie"],
            regions=["CN", "US"],
            genres=["Sci-Fi", "Drama"],
            keywords_include=["科幻", "action"],
            keywords_exclude=["恐怖"],
            min_rating=7.5,
            year_min=2020,
            year_max=2025,
            notifiers=["telegram"],
        )
        d = r.to_dict()
        assert d["name"] == "hot-movies"
        assert d["type_filter"] == ["movie"]
        assert d["min_rating"] == 7.5
        # 重新构造
        r2 = SubscriptionRule.from_dict(d)
        assert r2 == r

    def test_from_dict_drops_unknown_type(self) -> None:
        """type_filter 包含未知值时,日志告警并丢弃非法值。"""
        r = SubscriptionRule.from_dict(
            {"name": "r1", "type_filter": ["movie", "bogus", "tv"]}
        )
        assert r.type_filter == ["movie", "tv"]

    def test_from_dict_rejects_non_list_type_filter(self) -> None:
        with pytest.raises(TypeError):
            SubscriptionRule.from_dict({"name": "r1", "type_filter": "movie"})

    def test_from_dict_rejects_empty_name(self) -> None:
        with pytest.raises(ValueError):
            SubscriptionRule.from_dict({"name": ""})

    def test_from_dict_ignores_extra_fields(self) -> None:
        r = SubscriptionRule.from_dict(
            {"name": "r1", "future_field": "ignored"}
        )
        assert r.name == "r1"

    def test_from_dict_rejects_non_dict(self) -> None:
        with pytest.raises(TypeError):
            SubscriptionRule.from_dict(["not a dict"])  # type: ignore[arg-type]


# ============================================================
# 2. match — 单条规则的每个维度
# ============================================================


class TestMatch:
    def test_disabled_rule_never_matches(self) -> None:
        c = _make_content(title="任何片")
        rule = SubscriptionRule(name="r1", enabled=False, type_filter=["movie"])
        assert SubscriptionEngine().match(c, rule) is False

    def test_empty_rule_matches_everything(self) -> None:
        """空规则 = 不过滤 → 所有内容都命中。"""
        c = _make_content(title="任何片")
        assert SubscriptionEngine().match(c, SubscriptionRule(name="r1")) is True

    def test_type_filter_match(self) -> None:
        c = _make_content(type="movie")
        rule = SubscriptionRule(name="r1", type_filter=["movie", "tv"])
        assert SubscriptionEngine().match(c, rule) is True

    def test_type_filter_reject(self) -> None:
        c = _make_content(type="anime")
        rule = SubscriptionRule(name="r1", type_filter=["movie"])
        assert SubscriptionEngine().match(c, rule) is False

    def test_type_filter_none_means_any(self) -> None:
        c = _make_content(type="anime")
        rule = SubscriptionRule(name="r1", type_filter=None)
        assert SubscriptionEngine().match(c, rule) is True

    # ----- region -----
    def test_region_match_explicit_country(self) -> None:
        c = _make_content(raw_data={"origin_country": ["CN"]})
        rule = SubscriptionRule(name="r1", regions=["CN"])
        assert SubscriptionEngine().match(c, rule) is True

    def test_region_match_multiple_origin_countries(self) -> None:
        c = _make_content(raw_data={"origin_country": ["US", "GB"]})
        rule = SubscriptionRule(name="r1", regions=["GB"])
        assert SubscriptionEngine().match(c, rule) is True

    def test_region_fallback_to_original_language(self) -> None:
        """无 origin_country 时,根据 original_language 推国家码。"""
        c = _make_content(raw_data={"original_language": "ja"})
        rule = SubscriptionRule(name="r1", regions=["JP"])
        assert SubscriptionEngine().match(c, rule) is True

    def test_region_no_match(self) -> None:
        c = _make_content(raw_data={"original_language": "ja"})
        rule = SubscriptionRule(name="r1", regions=["CN"])
        assert SubscriptionEngine().match(c, rule) is False

    def test_region_rejects_when_no_signal(self) -> None:
        """origin_country 和 original_language 都没有 → 拒绝。"""
        c = _make_content(raw_data={})
        rule = SubscriptionRule(name="r1", regions=["CN"])
        assert SubscriptionEngine().match(c, rule) is False

    # ----- genres -----
    def test_genres_match_str(self) -> None:
        c = _make_content(genres=["Action", "Drama"])
        rule = SubscriptionRule(name="r1", genres=["Drama"])
        assert SubscriptionEngine().match(c, rule) is True

    def test_genres_match_int_id(self) -> None:
        """TMDB 风格的 genre_ids(整数列表)。"""
        c = _make_content(genres=[28, 12])  # 28 = Action, 12 = Adventure
        rule = SubscriptionRule(name="r1", genres=["28", "Drama"])
        assert SubscriptionEngine().match(c, rule) is True

    def test_genres_mixed_int_str_not_crash(self) -> None:
        """YAML 里 ``genres: [27, Horror]`` 时,int 元素 (TMDB genre_id) 必须
        不抛 ``'int' object has no attribute 'strip'``。

        这是 e2e-validation 阶段发现的真实回归:int genre 列表会让整条
        pipeline 抛未捕获异常并以 exit code 1 退出。
        """
        c = _make_content(genres=[27])  # 27 = TMDB Horror
        # 规则里混合 int (27) 和 str ("Horror")——str 端要能命中 content 的 int
        rule = SubscriptionRule(
            name="horror-int-mixed",
            genres=[27, "Horror"],  # type: ignore[list-item]
        )
        # 不应抛 AttributeError;两个元素都应被 str-ify 后视为 "27"/"Horror"
        assert SubscriptionEngine().match(c, rule) is True

    def test_genres_mixed_int_str_yaml_loading(self, tmp_path: Path) -> None:
        """YAML 加载路径(从 ``subscriptions.yaml`` 读出来)的端到端:int 不应炸。

        模拟用户写 ``genres: [27, Horror]`` 的合法用法,通过 ``load_rules`` 加载
        后跑 ``match``,应正常返回(不抛异常)。
        """
        p = tmp_path / "subs.yaml"
        p.write_text(
            yaml.safe_dump(
                [
                    {
                        "name": "horror-int-yaml",
                        "type_filter": ["movie"],
                        "genres": [27, "Horror"],  # 27 是 int,YAML 会原样保留
                    }
                ]
            ),
            encoding="utf-8",
        )
        rules = SubscriptionEngine.load_rules(p)
        c = _make_content(genres=[27], type="movie")
        # 不能抛 'int' object has no attribute 'strip'
        assert SubscriptionEngine(rules=rules).match(c, rules[0]) is True

    def test_genres_no_match(self) -> None:
        c = _make_content(genres=["Comedy"])
        rule = SubscriptionRule(name="r1", genres=["Drama"])
        assert SubscriptionEngine().match(c, rule) is False

    def test_genres_none_disables_filter(self) -> None:
        c = _make_content(genres=None)
        rule = SubscriptionRule(name="r1", genres=None)
        assert SubscriptionEngine().match(c, rule) is True

    # ----- min_rating -----
    def test_min_rating_pass(self) -> None:
        c = _make_content(vote_average=8.0)
        rule = SubscriptionRule(name="r1", min_rating=7.0)
        assert SubscriptionEngine().match(c, rule) is True

    def test_min_rating_fail(self) -> None:
        c = _make_content(vote_average=6.5)
        rule = SubscriptionRule(name="r1", min_rating=7.0)
        assert SubscriptionEngine().match(c, rule) is False

    def test_min_rating_missing_vote_rejects(self) -> None:
        """没评分的片子,有 min_rating 限制时一律拒绝。"""
        c = _make_content(vote_average=None)
        rule = SubscriptionRule(name="r1", min_rating=7.0)
        assert SubscriptionEngine().match(c, rule) is False

    # ----- year -----
    def test_year_min(self) -> None:
        c = _make_content(year=2023)
        rule = SubscriptionRule(name="r1", year_min=2024)
        assert SubscriptionEngine().match(c, rule) is False

    def test_year_range(self) -> None:
        c = _make_content(year=2023)
        rule = SubscriptionRule(name="r1", year_min=2020, year_max=2024)
        assert SubscriptionEngine().match(c, rule) is True

    def test_year_missing_rejects(self) -> None:
        c = _make_content(year=None)
        rule = SubscriptionRule(name="r1", year_min=2020)
        assert SubscriptionEngine().match(c, rule) is False

    # ----- keywords -----
    def test_keywords_include_english(self) -> None:
        c = _make_content(title="Inception", overview="A sci-fi heist")
        rule = SubscriptionRule(name="r1", keywords_include=["sci-fi", "drama"])
        assert SubscriptionEngine().match(c, rule) is True

    def test_keywords_include_chinese(self) -> None:
        c = _make_content(title="流浪地球", overview="中国科幻电影")
        rule = SubscriptionRule(name="r1", keywords_include=["科幻", "灾难"])
        assert SubscriptionEngine().match(c, rule) is True

    def test_keywords_include_match_in_original_title(self) -> None:
        c = _make_content(title="Submarine", original_title="サブマリーン")
        rule = SubscriptionRule(name="r1", keywords_include=["サブマ"])
        assert SubscriptionEngine().match(c, rule) is True

    def test_keywords_include_no_match(self) -> None:
        c = _make_content(title="Hello", overview="World")
        rule = SubscriptionRule(name="r1", keywords_include=["missing"])
        assert SubscriptionEngine().match(c, rule) is False

    def test_keywords_exclude_short_circuits(self) -> None:
        """exclude 命中 → 即使其它全过也 False。"""
        c = _make_content(
            title="Scary Movie",
            overview="恐怖剧情",
            vote_average=9.0,
        )
        rule = SubscriptionRule(
            name="r1",
            min_rating=5.0,
            keywords_exclude=["恐怖"],
        )
        assert SubscriptionEngine().match(c, rule) is False

    def test_keywords_case_insensitive(self) -> None:
        c = _make_content(title="INCEPTION")
        rule = SubscriptionRule(name="r1", keywords_include=["inception"])
        assert SubscriptionEngine().match(c, rule) is True

    def test_keywords_in_overview(self) -> None:
        c = _make_content(title="Untitled", overview="An epic battle of 科幻 fantasy")
        rule = SubscriptionRule(name="r1", keywords_include=["科幻"])
        assert SubscriptionEngine().match(c, rule) is True

    # ----- 复合 -----
    def test_combine_all_filters(self) -> None:
        c = _make_content(
            type="movie",
            year=2024,
            vote_average=8.2,
            genres=["Action"],
            overview="中国科幻动作",
            raw_data={"origin_country": ["CN"], "original_language": "zh"},
        )
        rule = SubscriptionRule(
            name="r1",
            type_filter=["movie"],
            regions=["CN"],
            genres=["Action"],
            min_rating=7.5,
            year_min=2023,
            keywords_include=["科幻"],
            keywords_exclude=["恐怖"],
        )
        assert SubscriptionEngine().match(c, rule) is True

    def test_combine_all_filters_one_fails(self) -> None:
        """AND 关系:任一不过则整条不命中。"""
        c = _make_content(
            type="movie",
            year=2024,
            vote_average=5.0,  # 评分不够
            genres=["Action"],
            raw_data={"origin_country": ["CN"]},
        )
        rule = SubscriptionRule(
            name="r1",
            type_filter=["movie"],
            regions=["CN"],
            min_rating=7.0,
        )
        assert SubscriptionEngine().match(c, rule) is False


# ============================================================
# 3. filter_contents — 批量
# ============================================================


class TestFilterContents:
    def test_one_content_one_rule_hit(self) -> None:
        c = _make_content(type="movie")
        rule = SubscriptionRule(name="r1", type_filter=["movie"])
        result = SubscriptionEngine(rules=[rule]).filter_contents([c])
        assert "r1" in result
        assert result["r1"] == [c]

    def test_no_match_drops_rule_from_result(self) -> None:
        c = _make_content(type="anime")
        rule = SubscriptionRule(name="r1", type_filter=["movie"])
        result = SubscriptionEngine(rules=[rule]).filter_contents([c])
        assert result == {}

    def test_one_content_multiple_rules(self) -> None:
        c = _make_content(type="movie", vote_average=8.0)
        r1 = SubscriptionRule(name="movies", type_filter=["movie"])
        r2 = SubscriptionRule(name="high-rated", min_rating=7.0)
        result = SubscriptionEngine(rules=[r1, r2]).filter_contents([c])
        assert result["movies"] == [c]
        assert result["high-rated"] == [c]

    def test_disabled_rule_skipped_even_if_matches(self) -> None:
        c = _make_content(type="movie")
        r1 = SubscriptionRule(name="enabled", type_filter=["movie"], enabled=True)
        r2 = SubscriptionRule(name="disabled", type_filter=["movie"], enabled=False)
        result = SubscriptionEngine(rules=[r1, r2]).filter_contents([c])
        assert "enabled" in result
        assert "disabled" not in result

    def test_explicit_rules_arg_overrides_engine_default(self) -> None:
        c = _make_content(type="movie")
        default_rule = SubscriptionRule(name="default", type_filter=["tv"])
        override_rule = SubscriptionRule(name="override", type_filter=["movie"])
        engine = SubscriptionEngine(rules=[default_rule])
        result = engine.filter_contents([c], rules=[override_rule])
        assert "default" not in result
        assert "override" in result
        assert result["override"] == [c]

    def test_preserves_rule_order(self) -> None:
        c = _make_content(type="movie")
        rules = [
            SubscriptionRule(name="zzz", type_filter=["movie"]),
            SubscriptionRule(name="aaa", type_filter=["movie"]),
        ]
        result = SubscriptionEngine(rules=rules).filter_contents([c])
        assert list(result.keys()) == ["zzz", "aaa"]

    def test_same_content_listed_in_multiple_buckets(self) -> None:
        """一条内容可命中多条规则,保留所有匹配关系(不跨规则去重)。"""
        c1 = _make_content(type="movie", title="X")
        c2 = _make_content(type="tv", title="Y")
        r1 = SubscriptionRule(name="movies", type_filter=["movie"])
        r2 = SubscriptionRule(name="tv", type_filter=["tv"])
        result = SubscriptionEngine(rules=[r1, r2]).filter_contents([c1, c2])
        assert result["movies"] == [c1]
        assert result["tv"] == [c2]

    def test_empty_input(self) -> None:
        rule = SubscriptionRule(name="r1", type_filter=["movie"])
        result = SubscriptionEngine(rules=[rule]).filter_contents([])
        assert result == {}


# ============================================================
# 4. YAML / JSON 加载 + 错误恢复
# ============================================================


class TestConfigLoading:
    def test_load_yaml_list_top_level(self, tmp_path: Path) -> None:
        p = tmp_path / "subs.yaml"
        p.write_text(
            yaml.safe_dump(
                [
                    {"name": "r1", "type_filter": ["movie"]},
                    {"name": "r2", "min_rating": 7.0},
                ]
            ),
            encoding="utf-8",
        )
        rules = SubscriptionEngine.load_rules(p)
        assert [r.name for r in rules] == ["r1", "r2"]
        assert rules[0].type_filter == ["movie"]
        assert rules[1].min_rating == 7.0

    def test_load_yaml_dict_with_subscriptions_key(self, tmp_path: Path) -> None:
        p = tmp_path / "subs.yaml"
        p.write_text(
            yaml.safe_dump(
                {
                    "subscriptions": [
                        {"name": "r1", "regions": ["CN"]},
                    ]
                }
            ),
            encoding="utf-8",
        )
        rules = SubscriptionEngine.load_rules(p)
        assert len(rules) == 1
        assert rules[0].regions == ["CN"]

    def test_load_json(self, tmp_path: Path) -> None:
        p = tmp_path / "subs.json"
        p.write_text(
            json.dumps([{"name": "r1", "year_min": 2024}], ensure_ascii=False),
            encoding="utf-8",
        )
        rules = SubscriptionEngine.load_rules(p)
        assert rules[0].year_min == 2024

    def test_load_yaml_with_chinese_keywords(self, tmp_path: Path) -> None:
        p = tmp_path / "subs.yaml"
        p.write_text(
            yaml.safe_dump(
                [
                    {
                        "name": "中文规则",
                        "keywords_include": ["科幻", "动作"],
                        "keywords_exclude": ["恐怖"],
                    }
                ],
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        rules = SubscriptionEngine.load_rules(p)
        assert rules[0].keywords_include == ["科幻", "动作"]
        assert rules[0].keywords_exclude == ["恐怖"]

    def test_load_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            SubscriptionEngine.load_rules(tmp_path / "nope.yaml")

    def test_load_wrong_format_raises(self, tmp_path: Path) -> None:
        p = tmp_path / "subs.yaml"
        p.write_text("not_a_dict_or_list: 42", encoding="utf-8")
        with pytest.raises(ValueError):
            SubscriptionEngine.load_rules(p)

    def test_load_duplicate_names_keeps_first(self, tmp_path: Path) -> None:
        p = tmp_path / "subs.yaml"
        p.write_text(
            yaml.safe_dump(
                [
                    {"name": "dup", "min_rating": 5.0},
                    {"name": "dup", "min_rating": 9.0},
                ]
            ),
            encoding="utf-8",
        )
        rules = SubscriptionEngine.load_rules(p)
        assert len(rules) == 1
        assert rules[0].min_rating == 5.0

    def test_module_level_load_rules_helper(self, tmp_path: Path) -> None:
        p = tmp_path / "subs.yaml"
        p.write_text(
            yaml.safe_dump([{"name": "r1"}]),
            encoding="utf-8",
        )
        assert len(load_rules(p)) == 1

    def test_save_and_reload_roundtrip(self, tmp_path: Path) -> None:
        original = [
            SubscriptionRule(
                name="r1",
                type_filter=["movie"],
                regions=["CN"],
                keywords_include=["科幻"],
                min_rating=7.0,
                year_min=2024,
            ),
        ]
        p = tmp_path / "subs.yaml"
        save_rules(original, p)
        reloaded = SubscriptionEngine.load_rules(p)
        assert reloaded == original

    def test_save_json_and_reload(self, tmp_path: Path) -> None:
        original = [SubscriptionRule(name="r1", min_rating=5.0)]
        p = tmp_path / "subs.json"
        save_rules(original, p)
        reloaded = SubscriptionEngine.load_rules(p)
        assert reloaded == original

    def test_from_config_file(self, tmp_path: Path) -> None:
        p = tmp_path / "subs.yaml"
        p.write_text(
            yaml.safe_dump([{"name": "r1", "type_filter": ["anime"]}]),
            encoding="utf-8",
        )
        engine = SubscriptionEngine.from_config_file(p)
        assert len(engine.rules) == 1
        assert engine.enabled_rules[0].type_filter == ["anime"]


# ============================================================
# 5. 与 ContentPipeline 的端到端集成
# ============================================================


class _SilentSource(SourceBase):
    """返回固定内容列表的伪 source。"""

    name: str = "_silent_test_source"

    def __init__(self, items: list[Content]) -> None:
        super().__init__(None)
        self._items = items
        self.fetch_calls = 0

    async def fetch(self) -> list[Content]:
        self.fetch_calls += 1
        return list(self._items)


class _RecordingNotifier(NotifierBase):
    """记录每次 send 的 content.title。"""

    name: str = "_rec"

    def __init__(self) -> None:
        super().__init__(None)
        self.sent_titles: list[str] = []

    async def send(self, content: Content) -> bool:
        self.sent_titles.append(content.title)
        return True


@pytest_asyncio.fixture
async def _pipeline_factory():
    """提供 (factory, _register_source, _register_notifier) — 让端到端测试自给自足。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pipeline_no_engine_runs_all(_pipeline_factory) -> None:
    """subscription_engine=None 时,行为与之前一致:全部 new_candidates 都进入通知。"""
    factory = _pipeline_factory
    items = [
        _make_content(title="A", external_id="1"),
        _make_content(title="B", external_id="2"),
    ]
    src = _SilentSource(items)
    notifier = _RecordingNotifier()
    pipeline = ContentPipeline(
        source=src,
        notifiers=[notifier],
        deduplicator=Deduplicator(factory),
        db_session_factory=factory,
        # subscription_engine 未传 → 默认 None
    )
    result = await pipeline.run()
    assert result.new == 2
    assert result.filtered == 0
    assert result.notified == 2
    assert sorted(notifier.sent_titles) == ["A", "B"]


@pytest.mark.asyncio
async def test_pipeline_engine_filters_some(_pipeline_factory) -> None:
    """engine 过滤掉一部分,filtered 计数 = new - notified。"""
    factory = _pipeline_factory
    items = [
        _make_content(
            title="CN Movie",
            type="movie",
            external_id="100",
            raw_data={"origin_country": ["CN"], "original_language": "zh"},
        ),
        _make_content(
            title="US Movie",
            type="movie",
            external_id="200",
            raw_data={"origin_country": ["US"], "original_language": "en"},
        ),
    ]
    src = _SilentSource(items)
    notifier = _RecordingNotifier()
    rule = SubscriptionRule(name="cn-only", regions=["CN"])
    engine = SubscriptionEngine(rules=[rule])
    pipeline = ContentPipeline(
        source=src,
        notifiers=[notifier],
        deduplicator=Deduplicator(factory),
        db_session_factory=factory,
        subscription_engine=engine,
    )
    result = await pipeline.run()
    assert result.new == 2
    assert result.filtered == 1
    assert result.notified == 1
    assert notifier.sent_titles == ["CN Movie"]


@pytest.mark.asyncio
async def test_pipeline_engine_no_match_filters_all(_pipeline_factory) -> None:
    """没有任何内容通过订阅 → 全部记为 filtered,notified=0。"""
    factory = _pipeline_factory
    items = [
        _make_content(
            title="A",
            external_id="100",
            raw_data={"origin_country": ["US"], "original_language": "en"},
        ),
        _make_content(
            title="B",
            external_id="200",
            raw_data={"origin_country": ["GB"], "original_language": "en"},
        ),
    ]
    src = _SilentSource(items)
    notifier = _RecordingNotifier()
    rule = SubscriptionRule(name="cn-only", regions=["CN"])
    engine = SubscriptionEngine(rules=[rule])
    pipeline = ContentPipeline(
        source=src,
        notifiers=[notifier],
        deduplicator=Deduplicator(factory),
        db_session_factory=factory,
        subscription_engine=engine,
    )
    result = await pipeline.run()
    assert result.new == 2
    assert result.filtered == 2
    assert result.notified == 0
    assert notifier.sent_titles == []


@pytest.mark.asyncio
async def test_pipeline_engine_disabled_rules_pass_all(_pipeline_factory) -> None:
    """engine 中所有规则都 disabled → 视为空,全部放行。"""
    factory = _pipeline_factory
    items = [_make_content(title="X", external_id="1")]
    src = _SilentSource(items)
    notifier = _RecordingNotifier()
    rule = SubscriptionRule(
        name="never", type_filter=["tv"], enabled=False  # 不可能命中
    )
    engine = SubscriptionEngine(rules=[rule])
    pipeline = ContentPipeline(
        source=src,
        notifiers=[notifier],
        deduplicator=Deduplicator(factory),
        db_session_factory=factory,
        subscription_engine=engine,
    )
    result = await pipeline.run()
    assert result.filtered == 0
    assert result.notified == 1
    assert notifier.sent_titles == ["X"]


@pytest.mark.asyncio
async def test_pipeline_filtered_still_persisted(_pipeline_factory) -> None:
    """被订阅规则过滤掉的内容仍应入库(在 ``content`` 表),只是不通知。

    这是设计:用户后续可以从历史里反查"被规则挡掉的内容",调规则。
    """
    factory = _pipeline_factory
    items = [
        _make_content(
            title="A",
            type="movie",
            external_id="1",
            raw_data={"origin_country": ["US"], "original_language": "en"},
        )
    ]
    src = _SilentSource(items)
    notifier = _RecordingNotifier()
    rule = SubscriptionRule(name="cn-only", regions=["CN"])
    engine = SubscriptionEngine(rules=[rule])
    pipeline = ContentPipeline(
        source=src,
        notifiers=[notifier],
        deduplicator=Deduplicator(factory),
        db_session_factory=factory,
        subscription_engine=engine,
    )
    await pipeline.run()

    async with factory() as session:
        rows = (await session.execute(select(Content))).scalars().all()
    assert len(rows) == 1
    assert rows[0].title == "A"


@pytest.mark.asyncio
async def test_pipeline_run_result_to_table_includes_filtered(_pipeline_factory) -> None:
    """``RunResult.to_table`` 应该把 filtered 字段也输出。"""
    factory = _pipeline_factory
    items = [
        _make_content(
            title="CN",
            raw_data={"origin_country": ["CN"], "original_language": "zh"},
            external_id="1",
        ),
        _make_content(
            title="US",
            raw_data={"origin_country": ["US"], "original_language": "en"},
            external_id="2",
        ),
    ]
    src = _SilentSource(items)
    notifier = _RecordingNotifier()
    rule = SubscriptionRule(name="cn", regions=["CN"])
    pipeline = ContentPipeline(
        source=src,
        notifiers=[notifier],
        deduplicator=Deduplicator(factory),
        db_session_factory=factory,
        subscription_engine=SubscriptionEngine(rules=[rule]),
    )
    result = await pipeline.run()
    table = result.to_table()
    # 列宽被 padding 对齐,所以 "filtered = 1" 中间有空格填充
    assert "filtered" in table
    assert "\n  filtered    " in table or "\n  filtered " in table
    assert "= 1" in table


@pytest.mark.asyncio
async def test_pipeline_combines_with_notify_dedup(_pipeline_factory) -> None:
    """订阅过滤 + 通知去重一起工作。

    步骤:同一条内容跑两次,第一次 new=1 notified=1,
    第二次 new=0(已在 DB)或 filtered=1(取决于订阅)/ notified=0。
    """
    factory = _pipeline_factory
    src = _SilentSource(
        [
            _make_content(
                title="CN",
                raw_data={"origin_country": ["CN"], "original_language": "zh"},
                external_id="1",
            )
        ]
    )
    notifier = _RecordingNotifier()
    rule = SubscriptionRule(name="cn", regions=["CN"])
    pipeline = ContentPipeline(
        source=src,
        notifiers=[notifier],
        deduplicator=Deduplicator(factory),
        db_session_factory=factory,
        subscription_engine=SubscriptionEngine(rules=[rule]),
    )

    r1 = await pipeline.run()
    assert r1.new == 1
    assert r1.filtered == 0
    assert r1.notified == 1

    # 第二次跑,内容已存在
    r2 = await pipeline.run()
    assert r2.new == 0
    assert r2.deduplicated == 1
    assert r2.filtered == 0
    assert r2.notified == 0
    assert notifier.sent_titles == ["CN"]


# ============================================================
# 6. ContentNotified 表写入回归
# ============================================================


@pytest.mark.asyncio
async def test_pipeline_persists_notified_row(_pipeline_factory) -> None:
    factory = _pipeline_factory
    src = _SilentSource(
        [
            _make_content(
                title="X",
                raw_data={"origin_country": ["CN"], "original_language": "zh"},
                external_id="42",
            )
        ]
    )
    notifier = _RecordingNotifier()
    rule = SubscriptionRule(name="cn", regions=["CN"])
    pipeline = ContentPipeline(
        source=src,
        notifiers=[notifier],
        deduplicator=Deduplicator(factory),
        db_session_factory=factory,
        subscription_engine=SubscriptionEngine(rules=[rule]),
    )
    await pipeline.run()
    async with factory() as session:
        rows = (await session.execute(select(ContentNotified))).scalars().all()
    assert len(rows) == 1
    assert rows[0].notifier_name == "_rec"
    assert rows[0].status == "success"
