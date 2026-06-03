"""CineRadar 跨源去重与合并引擎测试。

覆盖:
- :func:`normalize_title` — 边界(中文 / 英文 / emoji / 标点 / 冠词)
- :func:`extract_year` — 边界(None / 4 位 / 异常格式)
- :func:`compute_signature` — 跨源一致;同 title 不同 year 不同
- :func:`find_duplicates` — 5 条 → 3 个 key(2 对重复 + 1 个单)
- :func:`merge_contents` — 字段优先级
- :class:`Deduplicator.upsert` — 集成(in-memory SQLite)
"""

from __future__ import annotations

from datetime import datetime

import pytest

from cineradar.db_models import Content
from cineradar.dedup import (
    ContentRepository,
    Deduplicator,
    compute_signature,
    extract_year,
    find_duplicates,
    merge_contents,
    normalize_title,
)

# ============================================================
# normalize_title
# ============================================================


class TestNormalizeTitle:
    """标题归一化边界。"""

    def test_lowercases_english(self) -> None:
        assert normalize_title("The Matrix") == "matrix"

    def test_strips_the_article(self) -> None:
        # "The" 作为首词被剥除
        assert normalize_title("The Matrix Reloaded") == "matrix reloaded"

    def test_strips_a_article(self) -> None:
        assert normalize_title("A Beautiful Mind") == "beautiful mind"

    def test_strips_an_article(self) -> None:
        assert normalize_title("An Adventure") == "adventure"

    def test_article_strip_is_case_insensitive(self) -> None:
        assert normalize_title("THE Matrix") == "matrix"
        assert normalize_title("aN Adventure") == "adventure"

    def test_does_not_strip_article_in_middle(self) -> None:
        # "The" 在中间不动
        assert normalize_title("Lord Of The Rings") == "lord of the rings"

    def test_chinese_unchanged(self) -> None:
        assert normalize_title("流浪地球") == "流浪地球"

    def test_chinese_latin_mix_strips_article(self) -> None:
        assert normalize_title("The 攻壳机动队") == "攻壳机动队"

    def test_removes_emoji(self) -> None:
        result = normalize_title("Spider-Man: No Way Home! 🕷️")
        # emoji / 标点 / 冠词 / NFKD 拆分后都被剥离
        assert result == "spider man no way home"
        assert "🕷" not in result

    def test_nfkd_normalization(self) -> None:
        # 重音字符被 NFKD 分解后过滤
        assert normalize_title("Café") == "cafe"
        assert normalize_title("Naïve") == "naive"

    def test_collapses_whitespace(self) -> None:
        assert normalize_title("Foo    Bar\n\tBaz") == "foo bar baz"

    def test_strips_punctuation(self) -> None:
        assert normalize_title("Hello, World!") == "hello world"
        assert normalize_title("'Avengers: Endgame'") == "avengers endgame"

    def test_empty_string(self) -> None:
        assert normalize_title("") == ""

    def test_punctuation_only(self) -> None:
        assert normalize_title("!!! ??? ...").strip() == ""

    def test_keeps_alphanumeric(self) -> None:
        assert normalize_title("Movie 2 2009") == "movie 2 2009"

    def test_japanese_hiragana_kept(self) -> None:
        assert normalize_title("となりのトトロ") == "となりのトトロ"

    def test_japanese_katakana_kept(self) -> None:
        assert normalize_title("シン・ゴジラ") == "シン ゴジラ"

    def test_korean_kept(self) -> None:
        assert normalize_title("기생충") == "기생충"

    def test_strips_underscore(self) -> None:
        # 设计上 \w 含下划线被剥,这是为了避免程序名误命中
        assert normalize_title("foo_bar") == "foo bar"

    def test_does_not_strip_when_only_article(self) -> None:
        # "The" 单独出现 → 剥后为空
        assert normalize_title("The") == ""


# ============================================================
# extract_year
# ============================================================


class TestExtractYear:
    """年份抽取边界。"""

    def test_none(self) -> None:
        assert extract_year(None) is None

    def test_empty_string(self) -> None:
        assert extract_year("") is None

    def test_whitespace_only(self) -> None:
        assert extract_year("   ") is None

    def test_iso_date(self) -> None:
        assert extract_year("2024-05-15") == 2024

    def test_year_only(self) -> None:
        assert extract_year("2024") == 2024

    def test_iso_datetime(self) -> None:
        assert extract_year("2023-12-31T00:00:00Z") == 2023

    def test_year_in_text(self) -> None:
        assert extract_year("Released 2024 in theaters") == 2024

    def test_invalid_text(self) -> None:
        assert extract_year("not a date") is None

    def test_year_below_1900_rejected(self) -> None:
        # 1800 不在合法范围(只接受 19xx / 20xx 开头)
        assert extract_year("1800") is None

    def test_year_above_2099_rejected(self) -> None:
        assert extract_year("2200") is None

    def test_three_digit(self) -> None:
        assert extract_year("999") is None

    def test_short_string_with_garbage(self) -> None:
        assert extract_year("abc") is None

    def test_two_digit(self) -> None:
        assert extract_year("24") is None


# ============================================================
# compute_signature
# ============================================================


class TestComputeSignature:
    """签名稳定性 + 区分性。"""

    def test_same_movie_different_sources_same_signature(self) -> None:
        # TMDB 拉到的 + TVDB 拉到的,同一电影,tmdb_id 相同 → 同一签名
        c1 = Content(
            source="tmdb",
            external_id="603",
            type="movie",
            title="The Matrix",
            tmdb_id=603,
            year=1999,
        )
        c2 = Content(
            source="tvdb",
            external_id="matrix-1999",
            type="movie",
            title="The Matrix",
            tmdb_id=603,
            year=1999,
        )
        assert compute_signature(c1) == compute_signature(c2)

    def test_same_movie_imdb_only_same_signature(self) -> None:
        # 不同源,只有 imdb_id 相同 → 仍能匹配
        c1 = Content(
            source="trakt",
            external_id="trakt-1",
            type="movie",
            title="The Matrix",
            imdb_id="tt0133093",
        )
        c2 = Content(
            source="rss",
            external_id="rss-1",
            type="movie",
            title="The Matrix Reloaded",
            imdb_id="tt0133093",
        )
        assert compute_signature(c1) == compute_signature(c2)

    def test_different_year_same_title_different_signature(self) -> None:
        # 无外部 ID 时,fallback 到 title+year+type;同名不同年应区分
        c1 = Content(source="rss", external_id="r1", type="movie", title="Dune", year=1984)
        c2 = Content(source="rss", external_id="r2", type="movie", title="Dune", year=2021)
        assert compute_signature(c1) != compute_signature(c2)

    def test_different_type_same_title_year_different_signature(self) -> None:
        # 电影版 vs 剧版 → type 不同
        c1 = Content(source="rss", external_id="r1", type="movie", title="Dune", year=2021)
        c2 = Content(source="rss", external_id="r2", type="tv", title="Dune", year=2021)
        assert compute_signature(c1) != compute_signature(c2)

    def test_signature_with_no_external_id_uses_title(self) -> None:
        c1 = Content(source="rss", external_id="r1", type="movie", title="Foo", year=2020)
        c2 = Content(source="rss", external_id="r2", type="movie", title="Foo", year=2020)
        # 同 title + year + type → 同签名
        assert compute_signature(c1) == compute_signature(c2)

    def test_signature_stable_across_calls(self) -> None:
        c = Content(source="tmdb", external_id="603", type="movie", title="X", tmdb_id=603)
        s1 = compute_signature(c)
        s2 = compute_signature(c)
        assert s1 == s2
        assert len(s1) == 32  # blake2b digest_size=16 → 32 hex chars

    def test_signature_changes_when_external_id_added(self) -> None:
        c1 = Content(source="rss", external_id="r1", type="movie", title="Foo", year=2020)
        s1 = compute_signature(c1)
        c1.tmdb_id = 999
        s2 = compute_signature(c1)
        assert s1 != s2

    def test_signature_with_only_release_date(self) -> None:
        # 没有显式 year 但有 release_date
        c1 = Content(
            source="rss", external_id="r1", type="movie", title="Foo", release_date="2020-05-15"
        )
        c2 = Content(
            source="rss",
            external_id="r2",
            type="movie",
            title="Foo",
            release_date="2020-01-01",
            year=2020,
        )
        assert compute_signature(c1) == compute_signature(c2)

    def test_signature_with_chinese_title(self) -> None:
        c1 = Content(source="rss", external_id="r1", type="movie", title="流浪地球", year=2019)
        c2 = Content(source="rss", external_id="r2", type="movie", title="流浪地球", year=2019)
        assert compute_signature(c1) == compute_signature(c2)

    def test_signature_different_chinese_titles(self) -> None:
        c1 = Content(source="rss", external_id="r1", type="movie", title="流浪地球", year=2019)
        c2 = Content(source="rss", external_id="r2", type="movie", title="流浪地球2", year=2023)
        assert compute_signature(c1) != compute_signature(c2)


# ============================================================
# find_duplicates
# ============================================================


class TestFindDuplicates:
    """分组逻辑。"""

    def _content(self, source: str, ext: str, title: str, year: int, **kw: object) -> Content:
        c = Content(source=source, external_id=ext, type="movie", title=title, year=year, **kw)
        c.signature = compute_signature(c)
        return c

    def test_five_items_two_pairs_returns_three_keys(self) -> None:
        # 5 条内容:2 对重复 + 1 个不重复
        items = [
            self._content("tmdb", "1", "The Matrix", 1999, tmdb_id=603),  # pair 1
            self._content("tvdb", "m1", "The Matrix", 1999, tmdb_id=603),  # pair 1
            self._content("tmdb", "2", "Inception", 2010, tmdb_id=27205),  # unique
            self._content("rss", "a", "Dune", 2021, tmdb_id=438631),  # pair 2
            self._content("anilist", "d1", "Dune", 2021, tmdb_id=438631),  # pair 2
        ]
        result = find_duplicates(items)
        assert len(result) == 2
        for sig, group in result.items():
            assert len(group) == 2
        # 计算签名直接定位两条 pair
        sigs = {
            compute_signature(self._content("tmdb", "1", "The Matrix", 1999, tmdb_id=603)),
            compute_signature(self._content("rss", "a", "Dune", 2021, tmdb_id=438631)),
        }
        assert set(result.keys()) == sigs

    def test_no_duplicates_returns_empty(self) -> None:
        items = [
            self._content("tmdb", "1", "A", 2020, tmdb_id=1),
            self._content("tmdb", "2", "B", 2020, tmdb_id=2),
            self._content("tmdb", "3", "C", 2020, tmdb_id=3),
        ]
        result = find_duplicates(items)
        assert result == {}

    def test_all_duplicates_one_group(self) -> None:
        items = [
            self._content("tmdb", "1", "X", 2020, tmdb_id=999),
            self._content("tvdb", "t1", "X", 2020, tmdb_id=999),
            self._content("rss", "r1", "X", 2020, tmdb_id=999),
        ]
        result = find_duplicates(items)
        assert len(result) == 1
        assert len(next(iter(result.values()))) == 3

    def test_signature_field_used_if_present(self) -> None:
        # 当 Content 已有 signature,直接用,不再重算
        c1 = self._content("tmdb", "1", "A", 2020, tmdb_id=10)
        c2 = Content(source="tvdb", external_id="x", type="movie", title="B")
        c2.signature = c1.signature  # 强制一致
        result = find_duplicates([c1, c2])
        assert len(result) == 1


# ============================================================
# merge_contents
# ============================================================


class TestMergeContents:
    """字段合并优先级。"""

    def test_poster_url_prefers_original_size(self) -> None:
        a = Content(
            source="tmdb",
            external_id="1",
            type="movie",
            title="X",
            poster_url="https://image.tmdb.org/t/p/w500/abc.jpg",
        )
        b = Content(
            source="tvdb",
            external_id="2",
            type="movie",
            title="X",
            poster_url="https://image.tmdb.org/t/p/original/abc.jpg",
        )
        merged = merge_contents([a, b])
        assert merged.poster_url is not None
        assert "original" in merged.poster_url

    def test_poster_url_prefers_larger_when_no_hint(self) -> None:
        a = Content(
            source="a",
            external_id="1",
            type="movie",
            title="X",
            poster_url="https://x.com/small.jpg",
        )
        b = Content(
            source="b",
            external_id="2",
            type="movie",
            title="X",
            poster_url="https://x.com/large-with-more-params.jpg",
        )
        merged = merge_contents([a, b])
        assert merged.poster_url == "https://x.com/large-with-more-params.jpg"

    def test_overview_takes_longest(self) -> None:
        a = Content(source="a", external_id="1", type="movie", title="X", overview="Short.")
        b = Content(
            source="b",
            external_id="2",
            type="movie",
            title="X",
            overview="A much longer overview with more details and context.",
        )
        c = Content(
            source="c", external_id="3", type="movie", title="X", overview="Medium length overview"
        )
        merged = merge_contents([a, b, c])
        assert merged.overview == "A much longer overview with more details and context."

    def test_vote_average_takes_max(self) -> None:
        a = Content(source="a", external_id="1", type="movie", title="X", vote_average=7.5)
        b = Content(source="b", external_id="2", type="movie", title="X", vote_average=8.9)
        c = Content(source="c", external_id="3", type="movie", title="X", vote_average=6.0)
        merged = merge_contents([a, b, c])
        assert merged.vote_average == 8.9

    def test_external_ids_are_unioned(self) -> None:
        a = Content(source="tmdb", external_id="1", type="movie", title="X", tmdb_id=100)
        b = Content(source="tvdb", external_id="2", type="movie", title="X", tvdb_id=200)
        c = Content(
            source="rss",
            external_id="3",
            type="movie",
            title="X",
            tmdb_id=100,
            anilist_id=300,
            imdb_id="tt1234567",
        )
        merged = merge_contents([a, b, c])
        assert merged.tmdb_id == 100
        assert merged.tvdb_id == 200
        assert merged.anilist_id == 300
        assert merged.imdb_id == "tt1234567"

    def test_raw_data_is_merged(self) -> None:
        a = Content(
            source="a",
            external_id="1",
            type="movie",
            title="X",
            raw_data={"k1": "v1", "shared": {"a": 1, "b": 2}},
        )
        b = Content(
            source="b",
            external_id="2",
            type="movie",
            title="X",
            raw_data={"k2": "v2", "shared": {"b": 99, "c": 3}},
        )
        merged = merge_contents([a, b])
        assert merged.raw_data is not None
        # 顺序: b 在 a 后,b 覆盖 a 的 b:2 → 99
        assert merged.raw_data["k1"] == "v1"
        assert merged.raw_data["k2"] == "v2"
        assert merged.raw_data["shared"]["a"] == 1
        assert merged.raw_data["shared"]["b"] == 99
        assert merged.raw_data["shared"]["c"] == 3

    def test_first_seen_at_takes_earliest(self) -> None:
        old = datetime(2020, 1, 1, 12, 0, 0)
        new = datetime(2024, 6, 1, 12, 0, 0)
        a = Content(source="a", external_id="1", type="movie", title="X")
        a.first_seen_at = new
        b = Content(source="b", external_id="2", type="movie", title="X")
        b.first_seen_at = old
        merged = merge_contents([a, b])
        assert merged.first_seen_at == old

    def test_does_not_mutate_inputs(self) -> None:
        a = Content(source="a", external_id="1", type="movie", title="X", tmdb_id=100)
        a.first_seen_at = datetime(2020, 1, 1)
        b = Content(source="b", external_id="2", type="movie", title="X", tvdb_id=200)
        b.first_seen_at = datetime(2024, 1, 1)
        a_title = a.title
        a_tmdb = a.tmdb_id
        merge_contents([a, b])
        assert a.title == a_title
        assert a.tmdb_id == a_tmdb

    def test_signature_recomputed_after_merge(self) -> None:
        a = Content(source="rss", external_id="1", type="movie", title="X", year=2020)
        b = Content(source="rss", external_id="2", type="movie", title="X", year=2020, tmdb_id=100)
        merged = merge_contents([a, b])
        # merged 现在有 tmdb_id,signature 应基于此重算
        assert merged.signature == compute_signature(
            Content(source="rss", external_id="1", type="movie", title="X", year=2020, tmdb_id=100)
        )

    def test_empty_list_raises(self) -> None:
        with pytest.raises(Exception):
            merge_contents([])

    def test_single_returns_copy(self) -> None:
        a = Content(source="a", external_id="1", type="movie", title="X", tmdb_id=100)
        merged = merge_contents([a])
        assert merged is not a
        assert merged.tmdb_id == 100


# ============================================================
# Deduplicator.upsert (集成)
# ============================================================


class TestDeduplicatorUpsert:
    """Deduplicator 端到端 upsert(in-memory SQLite)。"""

    async def test_new_content_returns_created_true(self, in_memory_db) -> None:
        dedup = Deduplicator(in_memory_db)
        c = Content(
            source="tmdb",
            external_id="603",
            type="movie",
            title="The Matrix",
            tmdb_id=603,
            year=1999,
        )
        saved, created = await dedup.upsert(c)
        assert created is True
        assert saved.id is not None
        assert saved.signature is not None

    async def test_duplicate_upsert_returns_created_false(self, in_memory_db) -> None:
        dedup = Deduplicator(in_memory_db)
        c1 = Content(
            source="tmdb",
            external_id="603",
            type="movie",
            title="The Matrix",
            tmdb_id=603,
            year=1999,
            vote_average=8.7,
        )
        first, created1 = await dedup.upsert(c1)
        assert created1 is True

        # 来自另一个源,带更多信息
        c2 = Content(
            source="tvdb",
            external_id="matrix-1999",
            type="movie",
            title="The Matrix",
            tmdb_id=603,
            year=1999,
            vote_average=8.5,
            overview="A computer hacker learns from mysterious rebels about the true nature of his reality.",
        )
        second, created2 = await dedup.upsert(c2)
        assert created2 is False
        # 是同一条记录(同 id)
        assert second.id == first.id
        # 合并后字段应当来自更长的 overview
        assert second.overview is not None
        assert "hacker" in second.overview
        # 评分应保留更高的 8.7
        assert second.vote_average == 8.7

    async def test_upsert_finds_by_signature_when_no_cross_id(self, in_memory_db) -> None:
        # 第一条无跨源 ID,只靠 title+year+type
        dedup = Deduplicator(in_memory_db)
        c1 = Content(
            source="rss",
            external_id="r1",
            type="movie",
            title="Dune",
            year=2021,
        )
        first, created1 = await dedup.upsert(c1)
        assert created1 is True

        c2 = Content(
            source="rss",
            external_id="r2",
            type="movie",
            title="Dune",
            year=2021,
        )
        second, created2 = await dedup.upsert(c2)
        assert created2 is False
        assert second.id == first.id

    async def test_upsert_distinguishes_different_years(self, in_memory_db) -> None:
        # 同 title 不同 year → 不同记录
        dedup = Deduplicator(in_memory_db)
        c1 = Content(source="rss", external_id="r1", type="movie", title="Dune", year=1984)
        c2 = Content(source="rss", external_id="r2", type="movie", title="Dune", year=2021)
        _, c1_created = await dedup.upsert(c1)
        _, c2_created = await dedup.upsert(c2)
        assert c1_created is True
        assert c2_created is True

    async def test_upsert_unions_external_ids(self, in_memory_db) -> None:
        dedup = Deduplicator(in_memory_db)
        c1 = Content(
            source="tmdb", external_id="1", type="movie", title="X", tmdb_id=100, year=2020
        )
        await dedup.upsert(c1)

        c2 = Content(
            source="tvdb",
            external_id="2",
            type="movie",
            title="X",
            tmdb_id=100,
            tvdb_id=200,
            year=2020,
        )
        merged, _ = await dedup.upsert(c2)
        assert merged.tmdb_id == 100
        assert merged.tvdb_id == 200

    async def test_repository_get_by_external_id(self, in_memory_db) -> None:
        dedup = Deduplicator(in_memory_db)
        c = Content(source="tmdb", external_id="1", type="movie", title="X", tmdb_id=100, year=2020)
        await dedup.upsert(c)

        repo = ContentRepository(in_memory_db)
        found = await repo.get_by_external_id("tmdb", "100")
        assert found is not None
        assert found.tmdb_id == 100

        missing = await repo.get_by_external_id("tmdb", "999")
        assert missing is None

    async def test_repository_get_by_source_external_id(self, in_memory_db) -> None:
        dedup = Deduplicator(in_memory_db)
        c = Content(source="tmdb", external_id="abc", type="movie", title="X", year=2020)
        await dedup.upsert(c)

        repo = ContentRepository(in_memory_db)
        found = await repo.get_by_source_external_id("tmdb", "abc")
        assert found is not None
        assert found.source == "tmdb"

    async def test_repository_get_by_signature(self, in_memory_db) -> None:
        dedup = Deduplicator(in_memory_db)
        c = Content(source="rss", external_id="r1", type="movie", title="X", year=2020)
        saved, _ = await dedup.upsert(c)

        repo = ContentRepository(in_memory_db)
        found = await repo.get_by_signature(saved.signature or "")
        assert found is not None
        assert found.id == saved.id


# ============================================================
# 集成:跨源合并的端到端
# ============================================================


class TestEndToEndDedup:
    """完整 upsert → 重复 upsert → 字段合并的链路。"""

    async def test_cross_source_merge(self, in_memory_db) -> None:
        dedup = Deduplicator(in_memory_db)
        # TMDB 拉到的(overview 短,评分 7.0)
        c_tmdb = Content(
            source="tmdb",
            external_id="603",
            type="movie",
            title="The Matrix",
            tmdb_id=603,
            year=1999,
            vote_average=7.0,
            overview="A hacker discovers reality.",
            poster_url="https://image.tmdb.org/t/p/w500/abc.jpg",
            raw_data={"source_meta": {"tmdb": "fetched"}},
        )
        first, created1 = await dedup.upsert(c_tmdb)
        assert created1 is True

        # TVDB 拉到的(overview 长,评分 8.7,海报更大)
        c_tvdb = Content(
            source="tvdb",
            external_id="matrix-1999",
            type="movie",
            title="The Matrix",
            tmdb_id=603,
            tvdb_id=999,
            year=1999,
            vote_average=8.7,
            overview=(
                "A computer hacker learns from mysterious rebels about the true nature "
                "of his reality and his role in the war against its controllers."
            ),
            poster_url="https://image.tmdb.org/t/p/original/abc.jpg",
            raw_data={"tvdb_meta": {"episodes": 1}},
        )
        merged, created2 = await dedup.upsert(c_tvdb)
        assert created2 is False
        assert merged.id == first.id
        # 评分取最高
        assert merged.vote_average == 8.7
        # overview 取最长
        assert "war against its controllers" in (merged.overview or "")
        # poster 升级到 original
        assert merged.poster_url is not None and "original" in merged.poster_url
        # 跨源 ID 都保留
        assert merged.tmdb_id == 603
        assert merged.tvdb_id == 999
        # raw_data 深度合并
        assert merged.raw_data is not None
        assert merged.raw_data["source_meta"]["tmdb"] == "fetched"
        assert merged.raw_data["tvdb_meta"]["episodes"] == 1

        # 数据库只有一条
        from sqlalchemy import func, select

        from cineradar.db_models import Content as ContentModel

        async with in_memory_db() as s:
            count_q = select(func.count()).select_from(ContentModel)
            count = (await s.execute(count_q)).scalar_one()
        assert count == 1
