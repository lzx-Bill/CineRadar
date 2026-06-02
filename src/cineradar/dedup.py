"""CineRadar 跨源去重与合并引擎。

设计目标
--------
- **快**:用 hash + 字典查表,O(n) 分组;O(1) upsert 查找
- **稳**:用 NFKD + 小写 + 标点剥离,消除来源间格式差异
- **可合并**:同 signature 的多个 Content 实例可按字段优先级合并为一条
- **可回滚**:数据库层加 partial unique index 兜底,避免应用层失误时数据脏

模块组件
--------
- :func:`normalize_title` — 标题归一化(大小写 / 标点 / 空白 / 冠词)
- :func:`extract_year` — 从 ``release_date`` 字符串中抽取年份
- :func:`compute_signature` — 确定性签名(hash),用于跨源比对
- :func:`find_duplicates` — 按 signature 分组
- :func:`merge_contents` — 按字段优先级合并多个 Content
- :class:`ContentRepository` — 异步查询助手(by external id / by signature)
- :class:`Deduplicator` — 业务侧 ``upsert`` 入口(查 → 合并 / 插入 → 提交)
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Sequence
from copy import deepcopy
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cineradar.db_models import Content
from cineradar.exceptions import PipelineError


# ============================================================
# 标题归一化
# ============================================================

_WHITESPACE_PATTERN = re.compile(r"\s+")
# 常见英文冠词 — 全部小写比较;只剥离首单词(避免破坏 "The The" 之类)
# 末尾 $ 表示"The"作为整词时也剥(不留空白)
_LEADING_ARTICLE_PATTERN = re.compile(r"^(the|a|an)(?:\s+|$)", re.IGNORECASE)


def _is_cjk(ch: str) -> bool:
    """判断字符是否在 CJK 区块(用于决定相邻的 combining mark 是否保留)。"""
    cp = ord(ch)
    return (
        0x1100 <= cp <= 0x11FF  # Hangul Jamo(casefold 会拆出来)
        or 0x3040 <= cp <= 0x309F  # Hiragana + CJK combining marks
        or 0x30A0 <= cp <= 0x30FF  # Katakana
        or 0x4E00 <= cp <= 0x9FFF  # CJK Unified Ideographs
        or 0xAC00 <= cp <= 0xD7AF  # Hangul syllables
        or 0x3400 <= cp <= 0x4DBF  # CJK Extension A
        or 0x3130 <= cp <= 0x318F  # Hangul Compatibility Jamo
        or 0xA960 <= cp <= 0xA97F  # Hangul Jamo Extended-A
        or 0xD7B0 <= cp <= 0xD7FF  # Hangul Jamo Extended-B
    )


def _is_latin_letter(ch: str) -> bool:
    """判断字符是否为基本拉丁字母(用于判断相邻的 combining mark 是否剥离)。"""
    cp = ord(ch)
    return (0x41 <= cp <= 0x5A) or (0x61 <= cp <= 0x7A) or (0xC0 <= cp <= 0x024F)


def _should_keep(ch: str) -> bool:
    """判断字符是否保留为"字母数字 / CJK 字母"。标点 / emoji 会被替换为空格。"""
    if not ch:
        return False
    cp = ord(ch)
    if 0x61 <= cp <= 0x7A:  # a-z
        return True
    if 0x30 <= cp <= 0x39:  # 0-9
        return True
    if ch.isspace():
        return True
    if 0x1100 <= cp <= 0x11FF:  # Hangul Jamo
        return True
    if 0x3041 <= cp <= 0x309F:  # Hiragana + combining dakuten/handakuten
        return True
    if 0x30A1 <= cp <= 0x30F6:  # Katakana letters
        return True
    if cp == 0x30FC:  # Katakana prolonged sound mark (有意保留)
        return True
    if 0x30FD <= cp <= 0x30FF:  # half-width Katakana
        return True
    if 0x4E00 <= cp <= 0x9FFF:  # CJK Han
        return True
    if 0xAC00 <= cp <= 0xD7AF:  # Hangul syllables
        return True
    if 0x3400 <= cp <= 0x4DBF:  # CJK Extension A
        return True
    if 0x3130 <= cp <= 0x318F:  # Hangul Compatibility Jamo
        return True
    if 0xA960 <= cp <= 0xA97F:  # Hangul Jamo Extended-A
        return True
    if 0xD7B0 <= cp <= 0xD7FF:  # Hangul Jamo Extended-B
        return True
    return False


def normalize_title(title: str) -> str:
    """把标题归一化为可 hash 的字符串。

    流程:
        1. NFKD 兼容性分解(让 ``Café`` → ``Cafe`` + 组合符号)
        2. casefold 小写化
        3. 选择性过滤:
           - 拉丁字母后的 combining mark 剥离(→ "Cafe" / "Naive")
           - CJK 字母后的 combining mark 保留(→ "ゴ" 经 NFC 仍能复合)
           - 标点 / emoji → 替换为空格
        4. NFC 重组(CJK 的 dakuten 等被重新组合)
        5. 合并多余空白
        6. 剥离首冠词(the / a / an,含单独成词)

    边界:
        - 空字符串 / 纯标点 → 空串
        - 中文标题不变
        - 表情符号全部被剥离
        - CJK 标点(如 ``・``)被替换为空格
    """
    if not title:
        return ""

    # 1. NFKD 分解
    decomposed = unicodedata.normalize("NFKD", title)
    # 2. casefold
    lowered = decomposed.casefold()

    # 3. 逐字符过滤
    out: list[str] = []
    for ch in lowered:
        cat = unicodedata.category(ch)
        if cat.startswith("M"):  # Mark (含 Nonspacing / Enclosing / Spacing combining)
            # combining mark:仅在前一个非空白字符是 CJK 时保留
            # (拉丁字母后跟着的 diacritic 应被剥离)
            for prev in reversed(out):
                if prev.isspace():
                    continue
                if _is_cjk(prev):
                    out.append(ch)
                # 其他情况(拉丁 / 数字)→ 剥除
                break
            else:
                # 全是空白,不保留
                pass
        elif _should_keep(ch):
            out.append(ch)
        else:
            out.append(" ")  # 标点 / emoji → 空格

    # 4. NFC 重组(CJK combining mark 与 base 合成)
    composed = unicodedata.normalize("NFC", "".join(out))
    # 5. 合并空白
    collapsed = _WHITESPACE_PATTERN.sub(" ", composed).strip()
    # 6. 剥离首冠词
    stripped = _LEADING_ARTICLE_PATTERN.sub("", collapsed)
    return stripped.strip()


# ============================================================
# 年份抽取
# ============================================================

_YEAR_PATTERN = re.compile(r"(19|20)\d{2}")


def extract_year(release_date: str | None) -> int | None:
    """从 ``release_date`` 中抽取年份。

    支持:
        - ISO 日期:``"2024-05-15"`` → 2024
        - 纯年份:``"2024"`` → 2024
        - 含年份的混合文本:``"Released 2024-05-15"`` → 2024
        - 短年份范围:``"2024-01-01T00:00:00Z"`` → 2024
        - ``None`` / 空串 / 无年份 → ``None``

    只接受 1900–2099 范围,避免 4 位数字巧合命中。
    """
    if not release_date:
        return None
    text = release_date.strip()
    if not text:
        return None
    # 先尝试直接当 ISO 日期解析(前 4 位是年份)
    head = text[:4]
    if head.isdigit():
        year = int(head)
        if 1900 <= year <= 2099:
            return year
    # 退化:扫整串找第一个 4 位年份
    match = _YEAR_PATTERN.search(text)
    if match:
        return int(match.group(0))
    return None


# ============================================================
# Signature
# ============================================================

# 跨源 ID 字段 → (列名, 序列化前缀)
# 序列化前缀用于签名时区分 ID 来源,避免不同源巧合命中同 ID
_EXTERNAL_ID_FIELDS: tuple[tuple[str, str], ...] = (
    ("tmdb_id", "tmdb"),
    ("tvdb_id", "tvdb"),
    ("anilist_id", "anilist"),
    ("imdb_id", "imdb"),
)


def _stable_hash(payload: str) -> str:
    """blake2b 16 字节 hex(32 字符)— 足够唯一,列长 64 容纳。"""
    return hashlib.blake2b(payload.encode("utf-8"), digest_size=16).hexdigest()


def compute_signature(content: Content) -> str:
    """计算跨源合并用的确定性签名。

    优先级:
        1. 跨源 ID(tmdb_id / tvdb_id / anilist_id / imdb_id)中,任一存在就用
           排序后的 ``"源:id"`` 元组拼成 payload,再 hash
        2. 跨源 ID 全部缺失,回落到 ``title|year|type`` payload

    同一部电影不同源 → 相同 signature
    同名不同年的电影 → 不同 signature(年份是 payload 的一部分)
    """
    payload = _build_signature_payload(content)
    return _stable_hash(payload)


def _build_signature_payload(content: Content) -> str:
    """签名 payload 构造器(便于测试和复用)。"""
    # 1. 跨源 ID
    id_parts: list[str] = []
    for field, prefix in _EXTERNAL_ID_FIELDS:
        value = getattr(content, field, None)
        if value is None:
            continue
        id_parts.append(f"{prefix}:{value}")
    if id_parts:
        # 排序保证确定性
        id_parts.sort()
        return "|".join(id_parts)
    # 2. fallback: 归一化 title + year + type
    norm = normalize_title(content.title or "")
    year = extract_year(content.release_date) or content.year
    return f"{norm}|{year or ''}|{content.type or ''}"


# ============================================================
# 重复检测
# ============================================================


def find_duplicates(items: Sequence[Content]) -> dict[str, list[Content]]:
    """按 signature 把 ``items`` 分组,只保留长度 > 1 的组(视为重复)。

    返回 ``{signature: [Content, ...]}``。
    """
    groups: dict[str, list[Content]] = {}
    for item in items:
        sig = item.signature or compute_signature(item)
        groups.setdefault(sig, []).append(item)
    # 过滤掉单元素组
    return {sig: items for sig, items in groups.items() if len(items) > 1}


# ============================================================
# 字段合并策略
# ============================================================

# 海报 URL 优先级:含 "original" 的(TMDB 原图)> "w1280"/"w780" 等大尺寸 > 最长
_PREFERRED_POSTER_HINTS = ("original", "w1280", "w780", "w500", "w342", "w185")


def _pick_poster_url(contents: list[Content]) -> str | None:
    """挑最佳海报 URL。

    策略:按 ``_PREFERRED_POSTER_HINTS`` 的优先级匹配,都命中则取最长(通常含更多参数)。
    """
    candidates: list[str] = []
    for c in contents:
        url = c.poster_url
        if url:
            candidates.append(url)
    if not candidates:
        return None
    # 优先按 hint 排序,然后按长度
    def score(url: str) -> tuple[int, int]:
        for idx, hint in enumerate(_PREFERRED_POSTER_HINTS):
            if hint in url:
                return (idx, -len(url))
        return (len(_PREFERRED_POSTER_HINTS), -len(url))

    return sorted(candidates, key=score)[0]


def _pick_longest_overview(contents: list[Content]) -> str | None:
    """取最长非空 overview。"""
    best: str | None = None
    best_len = -1
    for c in contents:
        ov = c.overview
        if ov and len(ov) > best_len:
            best = ov
            best_len = len(ov)
    return best


def _pick_max_vote(contents: list[Content]) -> float | None:
    """取最高评分。"""
    best: float | None = None
    for c in contents:
        v = c.vote_average
        if v is not None and (best is None or v > best):
            best = v
    return best


def _merge_external_ids(contents: list[Content]) -> dict[str, Any]:
    """返回合并后的 ID 字典(对应 Content 的 ID 列)。"""
    out: dict[str, Any] = {}
    for field, _ in _EXTERNAL_ID_FIELDS:
        for c in contents:
            value = getattr(c, field, None)
            if value is not None:
                out[field] = value
                break
    return out


def _deep_merge_dicts(*dicts: dict[str, Any] | None) -> dict[str, Any] | None:
    """深度合并多个 dict:后面的覆盖前面的;嵌套 dict 递归合并。"""
    merged: dict[str, Any] = {}
    had_any = False
    for d in dicts:
        if not d:
            continue
        had_any = True
        for key, value in d.items():
            if (
                key in merged
                and isinstance(merged[key], dict)
                and isinstance(value, dict)
            ):
                merged[key] = _deep_merge_dicts(merged[key], value)
            else:
                merged[key] = deepcopy(value)
    return merged if had_any else None


def _pick_earliest_first_seen(contents: list[Content]) -> datetime | None:
    """取最早的 first_seen_at。"""
    best: datetime | None = None
    for c in contents:
        ts = c.first_seen_at
        if ts is None:
            continue
        if best is None or ts < best:
            best = ts
    return best


def _pick_preferred_text(values: list[str | None]) -> str | None:
    """取非空文本中的第一个非空(保序优先,用于 backdrop_url / original_title 等)。"""
    for v in values:
        if v:
            return v
    return None


def merge_contents(contents: list[Content]) -> Content:
    """按字段优先级把多条 Content 合并为一条新的 Content 实例。

    字段优先级:
        - ``poster_url``: 按 TMDB 尺寸 hint 优先(``original`` > ``w1280`` > ...),平手取最长
        - ``overview``: 最长非空
        - ``vote_average``: 最高
        - ``tmdb_id``/``tvdb_id``/``anilist_id``/``imdb_id``: 跨源并集
        - ``raw_data``: 深度合并
        - ``first_seen_at``: 最早
        - ``backdrop_url``/``original_title``: 保序,取第一个非空
        - ``year``/``release_date``/``title``/``type``/``source``/``external_id``:
          取第一个非空(保持主记录的"身份")

    不会修改入参;返回的 Content 尚未持久化,需调用方 ``add`` + ``commit``。
    """
    if not contents:
        raise PipelineError("merge_contents: 内容列表为空,无法合并")
    if len(contents) == 1:
        # 单条:返回浅拷贝,避免上游误改
        return _shallow_copy(contents[0])

    base = contents[0]
    merged = _shallow_copy(base)

    # 跨源 ID
    ids = _merge_external_ids(contents)
    for field, value in ids.items():
        setattr(merged, field, value)

    # 文本与分数
    merged.poster_url = _pick_poster_url(contents)
    merged.overview = _pick_longest_overview(contents)
    merged.vote_average = _pick_max_vote(contents)
    merged.backdrop_url = _pick_preferred_text([c.backdrop_url for c in contents])
    merged.original_title = _pick_preferred_text(
        [c.original_title for c in contents if c.original_title and c.original_title != c.title]
    )

    # raw_data 深度合并
    raw_merged = _deep_merge_dicts(*(c.raw_data for c in contents))
    if raw_merged is not None:
        merged.raw_data = raw_merged

    # first_seen_at: 最早
    earliest = _pick_earliest_first_seen(contents)
    if earliest is not None:
        merged.first_seen_at = earliest

    # 重新计算 signature(因为 ID 可能有变)
    merged.signature = compute_signature(merged)

    return merged


def _shallow_copy(c: Content) -> Content:
    """返回 ``Content`` 实例的浅拷贝(避免改原对象)。"""
    new = Content(
        source=c.source,
        external_id=c.external_id,
        type=c.type,
        title=c.title,
        original_title=c.original_title,
        year=c.year,
        overview=c.overview,
        poster_url=c.poster_url,
        backdrop_url=c.backdrop_url,
        vote_average=c.vote_average,
        genres=deepcopy(c.genres) if c.genres is not None else None,
        release_date=c.release_date,
        raw_data=deepcopy(c.raw_data) if c.raw_data is not None else None,
        signature=c.signature,
        tmdb_id=c.tmdb_id,
        tvdb_id=c.tvdb_id,
        anilist_id=c.anilist_id,
        imdb_id=c.imdb_id,
    )
    new.first_seen_at = c.first_seen_at
    new.updated_at = c.updated_at
    new.id = c.id
    return new


# ============================================================
# Repository — 异步查询助手
# ============================================================


class ContentRepository:
    """Content 表的异步查询助手。

    ``session_factory`` 是 ``async_sessionmaker[AsyncSession]`` 实例,
    每次方法调用都开新 session,内部 ``commit`` / ``rollback`` 自动化。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    # ---- 内部 helper ----
    async def _find_by_cross_id(
        self, session: AsyncSession, field: str, value: Any
    ) -> Content | None:
        stmt = select(Content).where(getattr(Content, field) == value)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    # ---- 公开 API ----
    async def get_by_external_id(self, source: str, external_id: str) -> Content | None:
        """按跨源 ID 查找 Content。

        ``source`` 必须是 ``tmdb`` / ``tvdb`` / ``anilist`` / ``imdb`` 之一;
        ``external_id`` 是对应来源的 ID 字符串(对整数 ID 也会自动转字符串比较)。

        用于 dedup 阶段:已知 ``tmdb_id`` 时,反查是否已存在同条目记录。
        """
        field = _cross_id_field(source)
        if field is None:
            return None
        # 整数列容错:tmdb_id 是 Integer,传入 "123" 也按 int 匹配
        try:
            typed_value: Any = int(external_id)
        except (TypeError, ValueError):
            typed_value = external_id
        async with self._session_factory() as session:
            return await self._find_by_cross_id(session, field, typed_value)

    async def get_by_source_external_id(
        self, source: str, external_id: str
    ) -> Content | None:
        """按数据源 + 源内 ID 查找(命中 ``uq_content_source_external`` 唯一约束)。"""
        async with self._session_factory() as session:
            stmt = select(Content).where(
                Content.source == source, Content.external_id == external_id
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def get_by_signature(self, signature: str) -> Content | None:
        """按 signature 查找(可能有多个,取最早一条)。"""
        async with self._session_factory() as session:
            stmt = (
                select(Content)
                .where(Content.signature == signature)
                .order_by(Content.first_seen_at.asc())
                .limit(1)
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def get(self, content_id: int) -> Content | None:
        async with self._session_factory() as session:
            return await session.get(Content, content_id)


def _cross_id_field(source: str) -> str | None:
    """``tmdb`` → ``tmdb_id`` 等。未知来源返回 ``None``。"""
    mapping = {
        "tmdb": "tmdb_id",
        "tvdb": "tvdb_id",
        "anilist": "anilist_id",
        "imdb": "imdb_id",
    }
    return mapping.get(source.lower())


# ============================================================
# Deduplicator — 业务侧 upsert 入口
# ============================================================


class Deduplicator:
    """跨源 upsert 协调器。

    用法::

        dedup = Deduplicator(session_factory)
        content, created = await dedup.upsert(new_content)

    查找顺序:
        1. 跨源 ID(tmdb_id / tvdb_id / anilist_id / imdb_id)→ 任一命中即合并
        2. signature → 命中即合并
        3. 都未命中 → 插入新行
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._repo = ContentRepository(session_factory)

    async def upsert(self, content: Content) -> tuple[Content, bool]:
        """Upsert 一条 Content。

        Returns:
            ``(content, created)``:
                - ``created=True`` 时是新插入
                - ``created=False`` 时是已存在并被合并
        """
        # 1. 预计算 signature(查 / 写都要用)
        content.signature = compute_signature(content)

        async with self._session_factory() as session:
            try:
                existing = await self._find_existing(session, content)
                if existing is not None:
                    # 合并:existing (DB) + content (新)
                    merged = merge_contents([existing, content])
                    # 把 DB 已有字段同步到 merged
                    merged.id = existing.id
                    merged.first_seen_at = existing.first_seen_at
                    # 直接修改 attached 对象
                    for col_field in _UPDATABLE_FIELDS:
                        setattr(existing, col_field, getattr(merged, col_field))
                    await session.commit()
                    await session.refresh(existing)
                    return existing, False
                # 2. 插入新行
                session.add(content)
                await session.commit()
                await session.refresh(content)
                return content, True
            except Exception as e:
                await session.rollback()
                raise PipelineError(f"upsert 失败: {e}") from e

    async def _find_existing(
        self, session: AsyncSession, content: Content
    ) -> Content | None:
        """先按跨源 ID 查,再按 signature 查。"""
        # 1. 跨源 ID
        for field, _ in _EXTERNAL_ID_FIELDS:
            value = getattr(content, field, None)
            if value is None:
                continue
            stmt = select(Content).where(getattr(Content, field) == value).limit(1)
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            if row is not None:
                return row
        # 2. signature
        if content.signature:
            stmt = (
                select(Content)
                .where(Content.signature == content.signature)
                .order_by(Content.first_seen_at.asc())
                .limit(1)
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()
        return None


# 允许在 upsert 中更新的字段(等于 merge 出来的字段,排除 id / 时间戳)
_UPDATABLE_FIELDS: tuple[str, ...] = (
    "title",
    "original_title",
    "year",
    "overview",
    "poster_url",
    "backdrop_url",
    "vote_average",
    "genres",
    "release_date",
    "raw_data",
    "signature",
    "tmdb_id",
    "tvdb_id",
    "anilist_id",
    "imdb_id",
)


__all__ = [
    "normalize_title",
    "extract_year",
    "compute_signature",
    "find_duplicates",
    "merge_contents",
    "ContentRepository",
    "Deduplicator",
]
