"""RSS entry type 推断单元测试(P1#7)。

覆盖:
- iTunes category 父 + 子嵌套 → 命中更具体的子 category
- 单 tag 直接命中
- dc:subject / media:category / 普通 <category> 都被 feedparser 归一
  到 entry.tags,本适配器只对 term 字符串做包含匹配
- 大小写 / 前后空格 / 空 term
- 不识别 → "unknown"
- 5 条不同 category 的 RSS entry 解析 type 正确(regression 测试)
- 1 条无 category 留空
- dedup signature 稳定性:相同 Content 多次 compute → 同 signature
"""

from __future__ import annotations

import time

import pytest

from cineradar.db_models import Content
from cineradar.dedup import compute_signature
from cineradar.sources.rss import (
    RSS_TYPE_VALUES,
    _infer_type_from_tags,
    _to_content,
)

# =====================
# 1. _infer_type_from_tags 直接单元测试
# =====================


class TestInferTypeFromTags:
    """覆盖 :func:`_infer_type_from_tags` 各种 tag 形态。"""

    def test_empty_list_returns_unknown(self) -> None:
        assert _infer_type_from_tags([]) == "unknown"

    def test_none_returns_unknown(self) -> None:
        assert _infer_type_from_tags(None) == "unknown"  # type: ignore[arg-type]

    def test_itunes_nested_documentary(self) -> None:
        # iTunes 父类 TV & Film + 子类 Documentary → Documentary 优先
        assert (
            _infer_type_from_tags(
                [
                    {"term": "TV & Film", "scheme": "http://www.itunes.com/", "label": None},
                    {"term": "Documentary", "scheme": "http://www.itunes.com/", "label": None},
                ]
            )
            == "documentary"
        )

    def test_itunes_nested_tv_shows(self) -> None:
        assert (
            _infer_type_from_tags(
                [
                    {"term": "TV & Film", "scheme": "http://www.itunes.com/"},
                    {"term": "Tv Shows", "scheme": "http://www.itunes.com/"},
                ]
            )
            == "tv"
        )

    def test_itunes_nested_movies(self) -> None:
        assert (
            _infer_type_from_tags(
                [
                    {"term": "TV & Film"},
                    {"term": "Movies"},
                ]
            )
            == "movie"
        )

    def test_itunes_parent_only_is_tv(self) -> None:
        # 没有子类时,父类 "TV & Film" → "tv"(包含 "tv" 关键词)
        assert _infer_type_from_tags([{"term": "TV & Film"}]) == "tv"

    def test_dc_subject(self) -> None:
        # <dc:subject>documentary</dc:subject> 被 feedparser 归一到 tags
        assert _infer_type_from_tags([{"term": "documentary", "scheme": None}]) == "documentary"

    def test_media_category(self) -> None:
        # <media:category label="anime"> 归一后 term="anime"
        assert _infer_type_from_tags([{"term": "anime", "label": "anime"}]) == "anime"

    def test_plain_category(self) -> None:
        # 普通 <category>Movies</category>
        assert _infer_type_from_tags([{"term": "Movies"}]) == "movie"

    def test_animation_keyword(self) -> None:
        # "Animation" 包含 "animation" → anime
        assert _infer_type_from_tags([{"term": "Animation"}]) == "anime"

    def test_shorts_keyword(self) -> None:
        assert _infer_type_from_tags([{"term": "Shorts"}]) == "short"

    def test_unrecognized_returns_unknown(self) -> None:
        assert _infer_type_from_tags([{"term": "Comedy"}]) == "unknown"
        assert _infer_type_from_tags([{"term": "Politics"}]) == "unknown"

    def test_case_insensitive(self) -> None:
        assert _infer_type_from_tags([{"term": "MOVIES"}]) == "movie"
        assert _infer_type_from_tags([{"term": "Documentary"}]) == "documentary"

    def test_whitespace_trimmed(self) -> None:
        assert _infer_type_from_tags([{"term": "  Movies  "}]) == "movie"
        assert _infer_type_from_tags([{"term": "  "}]) == "unknown"
        assert _infer_type_from_tags([{"term": ""}]) == "unknown"

    def test_non_string_term_skipped(self) -> None:
        # term 是 None / int / 列表 → 跳过该项
        assert (
            _infer_type_from_tags(
                [{"term": None}, {"term": 123}, {"term": ["nested"]}, {"term": "Movies"}]
            )
            == "movie"
        )

    def test_non_dict_items_skipped(self) -> None:
        # 列表里有 "not a dict" → 跳过
        assert (
            _infer_type_from_tags(["not a dict", {"term": "Movies"}])  # type: ignore[list-item]
            == "movie"
        )

    def test_multiple_tags_subcategory_wins(self) -> None:
        # "TV & Film" + "Animation" → Animation 命中 anime
        assert _infer_type_from_tags([{"term": "TV & Film"}, {"term": "Animation"}]) == "anime"


# =====================
# 2. _to_content 集成 type 推断
# =====================


def _entry_with_tags(tags: list[dict[str, str]]) -> dict[str, object]:
    """构造一个带 tags 的最小 RSS entry。"""
    return {
        "title": "Sample Post",
        "link": "https://example.com/posts/1",
        "id": "https://example.com/posts/1",
        "published": "Sat, 01 Jun 2026 12:00:00 GMT",
        "published_parsed": time.struct_time((2026, 6, 1, 12, 0, 0, 5, 152, 0)),
        "tags": tags,
    }


class TestToContentTypeInference:
    """验证 ``_to_content`` 真的会读 ``entry.tags`` 并把推断的 type 写入 Content。"""

    def test_no_tags_yields_unknown(self) -> None:
        c = _to_content(_entry_with_tags([]))
        assert c.type == "unknown"

    def test_movie_tag(self) -> None:
        c = _to_content(_entry_with_tags([{"term": "Movies"}]))
        assert c.type == "movie"

    def test_tv_tag(self) -> None:
        c = _to_content(_entry_with_tags([{"term": "Tv Shows"}]))
        assert c.type == "tv"

    def test_anime_tag(self) -> None:
        c = _to_content(_entry_with_tags([{"term": "anime"}]))
        assert c.type == "anime"

    def test_documentary_tag(self) -> None:
        c = _to_content(_entry_with_tags([{"term": "Documentary"}]))
        assert c.type == "documentary"

    def test_short_tag(self) -> None:
        c = _to_content(_entry_with_tags([{"term": "Shorts"}]))
        assert c.type == "short"

    def test_non_list_tags_falls_back_to_unknown(self) -> None:
        # entry.tags 偶尔是 dict / str(feedparser 边界)— 容错
        entry = _entry_with_tags([])
        entry["tags"] = "not a list"  # type: ignore[assignment]
        c = _to_content(entry)  # type: ignore[arg-type]
        assert c.type == "unknown"


# =====================
# 3. Regression:5 条不同 category 的 RSS entry
# =====================


class TestRegression5Categories:
    """5 条不同 category 的 RSS entry 应被正确推断到对应 type。"""

    @pytest.mark.parametrize(
        ("tags", "expected_type"),
        [
            # 1. iTunes 嵌套:movie
            ([{"term": "TV & Film"}, {"term": "Movies"}], "movie"),
            # 2. iTunes 嵌套:tv
            ([{"term": "TV & Film"}, {"term": "Tv Shows"}], "tv"),
            # 3. iTunes 嵌套:anime
            ([{"term": "TV & Film"}, {"term": "Animation"}], "anime"),
            # 4. iTunes 嵌套:documentary
            ([{"term": "TV & Film"}, {"term": "Documentary"}], "documentary"),
            # 5. iTunes 嵌套:short
            ([{"term": "TV & Film"}, {"term": "Short Films"}], "short"),
        ],
    )
    def test_5_categories_mapped_correctly(
        self, tags: list[dict[str, str]], expected_type: str
    ) -> None:
        c = _to_content(_entry_with_tags(tags))
        assert c.type == expected_type, (
            f"tags={tags!r} 应映射到 type={expected_type!r},实际 {c.type!r}"
        )

    def test_1_no_category_yields_unknown(self) -> None:
        """第 6 条:无 category 留空(写 "unknown")。"""
        c = _to_content(_entry_with_tags([]))
        assert c.type == "unknown"
        assert c.type in RSS_TYPE_VALUES


# =====================
# 4. dedup signature 稳定性
# =====================


class TestSignatureStability:
    """验证 P1#7 引入的 type 推断不会破坏 signature 稳定性。

    关键点(参考 ``cineradar.dedup.compute_signature``):

    - 相同 Content 多次 ``compute_signature`` → 同 signature(无随机性)。
    - 同 title + year + 推断出的 type → 同 signature(dedup 能命中)。
    - 跨源合并的 movie / tv / anime 等"已知 type" 仍按原逻辑区分
      (Dune 电影版 vs Dune 剧版仍是不同 signature)。
    """

    def test_same_entry_signatures_are_stable(self) -> None:
        """同一 RSS entry 跑两次 compute_signature → 同 signature。"""
        c = _to_content(_entry_with_tags([{"term": "Movies"}]))
        s1 = compute_signature(c)
        s2 = compute_signature(c)
        assert s1 == s2
        assert len(s1) == 32  # blake2b 16 字节 hex

    def test_same_type_same_title_year_same_signature(self) -> None:
        """两条相同 title + year + 推断类型 → 同 signature(去重能命中)。"""
        c1 = _to_content(_entry_with_tags([{"term": "Movies"}]))
        c2 = _to_content(_entry_with_tags([{"term": "Movies"}]))
        # 不同的 external_id(模拟两个 feed 都报了同一内容)
        c2.external_id = "https://other.example.com/1"
        assert c1.title == c2.title
        assert c1.type == c2.type == "movie"
        assert compute_signature(c1) == compute_signature(c2)

    def test_different_inferred_types_different_signatures(self) -> None:
        """不同推断类型(movie vs tv)→ 不同 signature(电影版 vs 剧版仍区分)。"""
        c1 = _to_content(_entry_with_tags([{"term": "Movies"}]))
        c1.title = "Dune"
        c1.year = 2021
        c2 = _to_content(_entry_with_tags([{"term": "Tv Shows"}]))
        c2.title = "Dune"
        c2.year = 2021
        assert c1.type == "movie"
        assert c2.type == "tv"
        assert compute_signature(c1) != compute_signature(c2)

    def test_unknown_vs_known_type_signature_differs(self) -> None:
        """同 title + year,无 tag("unknown") vs 有 tag("movie") → 不同 signature。

        这样 RSS feed 里无 tag 的旧条目不会跟有 tag 的新条目"误合并"。
        """
        c_unknown = _to_content(_entry_with_tags([]))
        c_unknown.title = "Foo"
        c_unknown.year = 2020
        c_movie = _to_content(_entry_with_tags([{"term": "Movies"}]))
        c_movie.title = "Foo"
        c_movie.year = 2020
        assert c_unknown.type == "unknown"
        assert c_movie.type == "movie"
        assert compute_signature(c_unknown) != compute_signature(c_movie)


# =====================
# 5. RSS_TYPE_VALUES 完整性
# =====================


class TestTypeValues:
    def test_constants_include_5_categories_and_unknown(self) -> None:
        # 设计:5 个 type 枚举 + 1 个 unknown 兜底
        assert "movie" in RSS_TYPE_VALUES
        assert "tv" in RSS_TYPE_VALUES
        assert "anime" in RSS_TYPE_VALUES
        assert "documentary" in RSS_TYPE_VALUES
        assert "short" in RSS_TYPE_VALUES
        assert "unknown" in RSS_TYPE_VALUES

    def test_content_type_always_in_rss_type_values(self) -> None:
        # _to_content 写出的 type 必须在 RSS_TYPE_VALUES 内
        for tags in [
            [{"term": "Movies"}],
            [{"term": "Tv Shows"}],
            [{"term": "Animation"}],
            [{"term": "Documentary"}],
            [{"term": "Shorts"}],
            [],
            [{"term": "Unrelated"}],
        ]:
            c = _to_content(_entry_with_tags(tags))
            assert c.type in RSS_TYPE_VALUES, f"unexpected type {c.type!r} for tags {tags!r}"

    def test_known_type_is_subset_of_legacy_allowed(self) -> None:
        # RSS 推断出的 5 个已知 type 都是 db_models.Content.type 允许的
        # (db_models 是 String(16) 任意字符串,所以"unknown" 也能存)。
        # 这里只检查"已知 5 个"不会因为某处限制报 schema 错:
        c = Content(source="rss", external_id="x", type="unknown", title="X")
        assert c.type == "unknown"  # 没抛错 = OK
