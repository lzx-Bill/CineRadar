# RSS 兜底数据源

> 状态:🟢 **v0.7 实装完成**。feedparser 解析 + 每 feed 1 req/s 限速 +
> fixture 模式 + 完整测试覆盖。

RSS 是 CineRadar 的"**兜底源**" — TMDB / TVDB / AniList / Trakt 覆盖不到
的长尾内容(博客 / 资讯站 / 字幕组 / 公告频道),通过 RSS 也能拉到。
本适配器**不承担内容质量责任**(RSS 源千差万别,字段格式不统一),
设计上偏向"宽容" — 解析失败 / 字段缺失的条目单条跳过,只把能用的内容
进 pipeline;订阅规则在 pipeline 端再过滤,这样 RSS 内容质量可以
逐步通过订阅规则收紧。

---

## 1. 实装状态

`src/cineradar/sources/rss.py` 提供两个公开的类:

```python
@register_source
class RSSSource(SourceBase):
    """真实数据源 — fetch() 拉 config 里配置的所有 RSS feed,合并去重。"""
    name: ClassVar[str] = "rss"

@register_source
class RSSFixtureSource(SourceBase):
    """从 fixtures/rss_feeds.json 读 mock 数据(--mock-data 用)。"""
    name: ClassVar[str] = "rss_fixture"
```

行为:

- `python -m cineradar list-sources` → 看到 `rss` + `rss_fixture` 都已注册
- `python -m cineradar run-once --source rss --notifier console --mock-data`
  → 走 fixture,5 条 mock entries(2 feed × 2-3 条)拉取 + 通知
- `python -m cineradar run-once --source rss --notifier console`
  (真实模式,无 feeds 配置) → 安静返回空列表(info 日志)
- 真实模式 + 配置了 feeds → 串行拉每个 feed,合并去重后通知

---

## 2. 启用与配置

### 2.1 .env — 不需要任何凭据

RSS 是公开协议,本适配器**不读取任何 secret / token**。`.env` 无需改动。

### 2.2 config/default.yaml — 启用并配置 feeds

```yaml
sources:
  rss:
    enabled: false                    # raw intent — 默认关(避免空 feeds 时无意义)
    enabled_mode: auto                # auto/always/never:auto = 不挡(没 feeds 也安静返回空)
    type: movie
    schedule: "0 */4 * * *"          # 每 4 小时
    options:
      feeds:                         # 留空 = 不拉;填 URL 列表
        - https://example.com/movies.xml
        - https://blog.example.com/feed/
        - https://feeds.example.com/podcast.xml
      # type: movie                # 占位 — RSS 没可靠字段判断 movie/tv/anime
```

CLI 行为:

- `enabled=false` → `--source rss --mock-data` 仍可用(走 `rss_fixture`);`--source rss`(无 mock)时,如果 `enabled_mode=auto` 或 `always` 仍可跑(无 feeds 时安静返回空)
- `enabled=true` + `feeds: []` → 静默返回空 + info 日志
- `enabled=true` + `feeds: [...]` → 拉所有 feeds,合并去重

### 2.3 `enabled_mode` 三种模式(P1#6,跟 Trakt 行为一致)

| 模式 | 行为 |
| --- | --- |
| `auto` (默认) | RSS 在 `auto` 模式下不需要 env var / feeds — fetch() 内部空 feeds 走安静返回空;不会被 `run-once` 跳过 |
| `always` | 强制 enabled=True |
| `never` | 强制 enabled=False,静默跳过 |

---

## 3. 字段映射

feedparser 解析后的一条 RSS entry 映射到 `Content`:

| RSS / Atom 字段 | Content 字段 | 说明 |
| --- | --- | --- |
| `id` / `guid` / `link` | `external_id` (str) | 按 id → guid → link → title 顺序 fallback |
| `title` | `title` (str) | 必填,缺则跳过该条 |
| `summary` / `description` | `overview` (str) | 截到 500 字符 |
| `published_parsed` / `updated_parsed` | `release_date` (str) | ISO `YYYY-MM-DD` |
| `published` (RFC 2822) | (fallback) | 用 `email.utils.parsedate_to_datetime` 解析 |
| `link` | (在 `raw_data` 里) | 不下沉,留给上层 |
| `author` | (在 `raw_data` 里) | 同上 |
| – | `source` | 硬编码 `"rss"` |
| – | `type` | 硬编码 `"movie"`(本版本没可靠字段判断 movie/tv/anime) |
| – | `vote_average` / `genres` / `region` | **留空** — RSS 不提供,订阅规则可按空集匹配失败显式排除 |

### 3.1 签名(signature)

RSS 没有跨源 ID 字段(``tmdb_id`` / ``imdb_id`` 等),只能用
``title + pubDate + year`` 算 signature(参考 `cineradar.dedup.compute_signature`
的 fallback 路径)。

具体:``release_date`` 已经塞进 Content 的对应字段,dedup 引擎会
按 ``title | year | type`` 拼 payload 然后 hash —
**同一 RSS feed 重复发同一条目不会重复入库**;但跨 RSS feed 的相同内容
(比如两个资讯站都转发了同一条新闻)会按 title+date 命中同一 signature,
正确合并。

---

## 4. 限速

每个 feed **1 req/s**(``asyncio.Lock`` + sliding window) — RSS 源通常托管在
博客 / WordPress / 中小资讯站,无脑并发容易被 WAF 拦。1 req/s 已经是温和限制。
单 feed 内的多条 entry 共享一次 HTTP 请求(feedparser 一锅端)。

测试覆盖:`tests/test_source_rss.py::TestRSSSource::test_per_feed_rate_limit`
(同一 feed 连续 2 次拉取,验证至少 1s 完成)。

---

## 5. 错误隔离

| 错误 | 处理 |
| --- | --- |
| 单 feed 4xx / 5xx | 跳过该 feed,不影响其他 feed(``SourceError`` 进 errors 列表) |
| 单 feed 抓取超时 | 跳过该 feed,继续下一个 |
| 单 feed 解析失败(bozo) | 跳过该 feed,继续下一个 |
| 单 entry 缺 title | 跳过该 entry,不影响其他 entry |
| **全部 feed 失败** | 抛 :class:`SourceError`(上层 pipeline 会捕获) |
| 单 feed 返回空 entries | 静默跳过(不算失败) |

设计原则:只要有一个 feed 成功拉至少一条,``fetch()`` 就返回非空结果;
只有**全部**都失败才升级为顶层错误(让 pipeline 把它记到 errors,其他
source 继续)。

---

## 6. CLI 用法

```bash
# 1) Mock 模式(无 feeds 配置,走 fixture)
uv run python -m cineradar run-once --source rss --notifier console --mock-data

# 2) 真实模式(feeds 在 default.yaml 或 local.yaml)
uv run python -m cineradar run-once --source rss --notifier console

# 3) 全部 source 拉一遍(mock)
uv run python -m cineradar run-once --source all --notifier console --mock-data

# 4) 与订阅规则配合:RSS 内容质量用订阅规则收紧
#    config/subscriptions.yaml 里加:
#      - name: rss-quality-floor
#        enabled: true
#        type_filter: [movie]
#        keywords_include: [电影, 影评, 预告, 评分]
#        notifiers: [telegram]
```

退出码:

| 场景 | 退出码 |
| --- | --- |
| 全部成功(包含"无 feeds 配置返回空") | 0 |
| 全部 feeds 抓取失败 | 1(运行时错误,pipeline 记录) |

---

## 7. 订阅规则建议

RSS 内容质量靠订阅规则把关 — 推荐配置:

```yaml
subscriptions:
  # 高质量 RSS 走 telegram
  - name: rss-quality-floor
    enabled: true
    type_filter: [movie]
    keywords_include: [电影, 影评, 预告, 评分, 影史, 上映]
    keywords_exclude: [广告, 推广, 软文]
    notifiers: [telegram]

  # 兜底:所有 rss 内容都进 console
  - name: rss-all
    enabled: true
    type_filter: [movie]
    notifiers: [console]
```

---

## 8. 相关链接

- 实装: `src/cineradar/sources/rss.py`(393 行)
- 测试: `tests/test_source_rss.py`(28 用例)
- Fixture: `src/cineradar/fixtures/rss_feeds.json`(2 mock feeds, 5 entries)
- feedparser 文档: https://feedparser.readthedocs.io/
- HTTP Accept 头说明: https://www.rssboard.org/rss-mime-type-application-rss-xml
