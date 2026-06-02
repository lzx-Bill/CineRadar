# 跨源去重与合并引擎

> 模块: `src/cineradar/dedup.py`
> 配套: `Content` ORM (`src/cineradar/db_models.py`) 上的 partial unique index
> 测试: `tests/test_dedup.py` (67 用例)

## 1. 目标

CineRadar 同时从 TMDB / TVDB / AniList / IMDB / RSS 等多个数据源拉取新内容。
同一电影在不同源的记录字段差异巨大(标题写法不同、海报分辨率不同、overview
详略不同、评分精度不同),简单按 `(source, external_id)` 唯一定位会产生大量
"看似不同" 的重复行。

跨源去重引擎做三件事:

1. **归一化** — 把异构字段统一到可比较的形态
2. **签名** — 确定性 hash,让 "不同源同一电影" 生成同一 signature
3. **合并** — 同一 signature 的多条记录按字段优先级合并为一条

## 2. 算法概览

```
新记录 ─┐
        ├─→ normalize_title + extract_year ─┐
DB 记录 ┘                                    ▼
                                    ┌─── signature A ───┐
                                    │                   │
                                    │   跨源 ID 命中?   │── Yes ──→ 走 ID 合并
                                    │                   │
                                    └──── 签名匹配? ────┘── No
                                                              │
                                                              ▼
                                                          走签名合并
                                                              │ No
                                                              ▼
                                                          插入新行
```

整体复杂度: **O(n) 分组 + O(1) 单条 upsert**。
n 是单次拉取周期的记录数(实际数据规模 < 1k,完全够用)。

## 3. Signature 生成规则

签名的核心是 "相同内容 → 相同字符串 → 相同 hash"。

```python
def _build_signature_payload(content: Content) -> str:
    # 1. 跨源 ID 优先
    id_parts = []
    for field, prefix in [("tmdb_id", "tmdb"), ("tvdb_id", "tvdb"),
                          ("anilist_id", "anilist"), ("imdb_id", "imdb")]:
        v = getattr(content, field, None)
        if v is not None:
            id_parts.append(f"{prefix}:{v}")
    if id_parts:
        return "|".join(sorted(id_parts))      # e.g. "tmdb:603|imdb:tt0133093"
    # 2. fallback:归一化 title + year + type
    return f"{normalize_title(title)}|{year or ''}|{type}"
```

payload 经 `hashlib.blake2b(payload, digest_size=16).hexdigest()` 变成
**32 字符 hex 字符串**,写入 `Content.signature` 列(列长 64,有余量)。

### 3.1 跨源 ID 优先的原因

- TMDB 数字 ID 本身是全球唯一键,误差为零
- 即便 title 在源之间写法不一(比如 "Avengers: Endgame" vs "复仇者联盟4"),
  只要 ``tmdb_id`` 相同,就能匹配
- 比 "title 相似度" 类的方案更确定、零误判

### 3.2 ID 排序保证确定性

`id_parts.sort()` 是关键:不同 source 拉取时,字段填入顺序可能不同,
排序后 payload 一致,hash 一致。

## 4. 标题归一化(`normalize_title`)

```python
The Matrix           → matrix           (大小写 + 冠词)
Café                 → cafe             (NFKD + 剥重音)
Naïve                → naive            (同上)
Spider-Man: No Way Home! 🕷  → spider man no way home  (标点 / emoji 剥离)
シン・ゴジラ            → シン ゴジラ       (CJK 标点 → 空格,kana 保留)
流浪地球              → 流浪地球          (CJK 保留)
기생충                → 기생충            (Hangul 保留;casefold 拆 Jamo → NFC 复合)
```

实现要点:

1. **NFKD 分解** — 把组合字符拆开(`Café` → `Cafe` + combining acute)
2. **casefold** — Unicode 完整小写化(同时会把 Hangul syllables 拆成 Jamo,
   后面 NFC 会再合回)
3. **逐字符过滤**:
   - 拉丁字母后的 combining mark → 剥
   - CJK 字母后的 combining mark → 保留(待 NFC 复合)
   - 标点 / emoji → 替换为空格
4. **NFC 重组** — 重新合成 CJK 字符(`ゴ` 等)
5. **合并空白** + **剥首冠词(the / a / an)**

## 5. 字段合并策略(`merge_contents`)

| 字段 | 策略 | 说明 |
|------|------|------|
| `poster_url` | TMDB 尺寸 hint 优先:`original` > `w1280` > `w780` > `w500` > ... 平手取最长 | 海报通常源 URL 越长参数越全 |
| `backdrop_url` | 保序取第一个非空 | backdrop 没有质量分级 |
| `overview` | 最长非空 | 长版 overview 通常更详尽 |
| `vote_average` | 最高 | 高分优先;但仍是同一 record |
| `tmdb_id` / `tvdb_id` / `anilist_id` / `imdb_id` | 跨源并集(任一源有就保留) | 一条记录承载多源 ID |
| `raw_data` | 深度 dict 合并 | 保留多源的原始 payload,供后续 pipeline 排查 |
| `first_seen_at` | 最早的 | 第一次见到的时间,不再被覆盖 |
| `original_title` | 第一个与 `title` 不同的非空 | 原始名 ≠ 当前名,保留 |
| `signature` | 重新计算 | 跨源 ID 合并后可能变化 |
| `title` / `type` / `source` / `external_id` | 第一条的非空 | 保持"主记录"身份 |

不修改入参:返回新的 `Content` 实例,只把 `id` / `first_seen_at` 沿用已有 DB 记录。

## 6. 数据库层防护(partial unique index)

应用层去重失败的情况下,数据库层兜底:

```sql
CREATE UNIQUE INDEX uq_content_tmdb_id    ON content (tmdb_id)    WHERE tmdb_id    IS NOT NULL;
CREATE UNIQUE INDEX uq_content_tvdb_id    ON content (tvdb_id)    WHERE tvdb_id    IS NOT NULL;
CREATE UNIQUE INDEX uq_content_anilist_id ON content (anilist_id) WHERE anilist_id IS NOT NULL;
CREATE UNIQUE INDEX uq_content_imdb_id    ON content (imdb_id)    WHERE imdb_id    IS NOT NULL;
```

- 配合 ORM 中 `Index(..., unique=True, sqlite_where=text("col IS NOT NULL"))`
- 含义:当 ID 列非空时必须唯一;为 NULL 时允许多行
- 同时 `uq_content_source_external` 仍保留为 `(source, external_id)` 唯一
  约束,保证 origin 唯一

实测:两条 `tmdb_id=100` 记录会触发 `IntegrityError`,两条 `tmdb_id=NULL`
可正常插入。

## 7. 性能说明

### 7.1 单条 `compute_signature`

- NFKD + casefold + 线性 scan + NFC:对单条标题 < 100µs
- blake2b(digest_size=16):对 < 1KB payload < 50µs
- 合计:单条 < 200µs

### 7.2 `find_duplicates` 字典查表

```python
groups: dict[str, list[Content]] = {}
for item in items:
    sig = item.signature or compute_signature(item)
    groups.setdefault(sig, []).append(item)
```

- 时间复杂度: **O(n)**
- 空间复杂度: **O(n)** (最坏情况,全部唯一)
- 实际 1000 条记录 < 5ms
- **不使用 difflib**:`difflib.SequenceMatcher` 是 O(n²),1k 记录就要秒级

### 7.3 `Deduplicator.upsert` 查表

```python
for field, _ in _EXTERNAL_ID_FIELDS:        # 4 个 ID 字段
    ...
    SELECT ... WHERE col = :value LIMIT 1   # 命中 → 返回
WHERE signature = :sig ORDER BY first_seen_at LIMIT 1
```

- 走 primary unique index(已建): < 1ms
- 走 signature 索引(`ix_content_signature`): < 1ms
- 最坏 5 次 SELECT + 1 次 UPDATE/INSERT,单条 < 10ms

## 8. 公开 API 速查

```python
from cineradar.dedup import (
    normalize_title,
    extract_year,
    compute_signature,
    find_duplicates,
    merge_contents,
    ContentRepository,
    Deduplicator,
)
```

| 函数 / 类 | 用途 |
|-----------|------|
| `normalize_title(title)` | 归一化单条标题 |
| `extract_year(release_date)` | 从日期字符串抽年 |
| `compute_signature(content)` | 算签名 |
| `find_duplicates(items)` | 字典分组 |
| `merge_contents(list[Content])` | 字段优先级合并 |
| `ContentRepository.get_by_external_id(src, ext_id)` | 跨源 ID 查 |
| `ContentRepository.get_by_source_external_id(src, ext_id)` | origin 查 |
| `ContentRepository.get_by_signature(sig)` | 签名查 |
| `Deduplicator(session_factory).upsert(content)` | 主入口,返回 `(content, created)` |

## 9. 错误处理

- `Deduplicator.upsert` 内部捕获所有 SQLAlchemy 异常 → 抛 `PipelineError` 并 rollback
- 应用层只需 `try / except PipelineError` 即可

## 10. 扩展点

未来可能的优化方向:

- **fuzzy 兜底**:当跨源 ID 和 signature 都不命中时,可用 trigram 相似度
  做最后一层兜底(目前未实现,1k 量级不需要)
- **批量 upsert**:目前是逐条 upsert,可改为 `executemany` + 单次 commit
- **多语言冠词**:目前只剥英文 the / a / an,日文 「」或法文 le / la 可后续扩展
- **Postgres 适配**:`sqlite_where` 在 Postgres 不可用,需要 `postgresql_where`
  (SQLAlchemy 2.0 同时支持,但需要 dialect-aware migration)
