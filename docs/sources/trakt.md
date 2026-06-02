# Trakt 数据源(占位)

> 状态:🟡 **Phase 2 占位实现**。`name` 已注册到全局表,
> `fetch()` 当前返回空列表并打 WARN。**不**接真实 API。
> 完整实装见 [路线图 v0.7](../../README.md#路线图)。

Trakt([trakt.tv](https://trakt.tv/))是社区驱动的影视追踪服务,
提供 trending / anticipated / popular / watchlist / calendar 等多类榜单。
本模块为 CineRadar 的"全网补充"位预留,后续可补到 TMDB 覆盖不到的角度
(社区口碑、个性化清单等)。

---

## 1. 当前行为

`src/cineradar/sources/trakt.py` 的 `TraktSource`:

```python
@register_source
class TraktSource(SourceBase):
    name: ClassVar[str] = "trakt"

    async def fetch(self) -> list[Content]:
        # 当前:打一条 WARNING,返回 []
        # 未来:调 Trakt REST API,字段映射成 Content
```

行为:

- `python -m cineradar list-sources` → 看到 `trakt` 已注册
- `python -m cineradar run-once --source trakt` → fetch 返回 `[]`,
  整个 pipeline 走空数据(没有 errors,没有 notified)
- `python -m cineradar run-once --source all --mock-data` →
  `--mock-data` 模式下 `trakt` 没有对应 fixture,会被 CLI 自动跳过,
  打一行 `[WARN] --source 'trakt' 在 mock 模式下没有 fixture, 自动跳过。`

每个 `TraktSource` 实例只 warn 一次(避免日志洪水)。

---

## 2. 已规划的真实实现要点(Phase 3)

### 2.1 认证

OAuth 2.0 client credentials flow:
- `TRAKT_CLIENT_ID` — Trakt 应用 ID(https://trakt.tv/oauth/applications 注册)
- `TRAKT_CLIENT_SECRET` — Trakt 应用 secret

```ini
# .env(未来需要)
TRAKT_CLIENT_ID=your-trakt-client-id
TRAKT_CLIENT_SECRET=your-trakt-client-secret
```

应用只需 client credentials 级别权限(读取公开榜单),不需 user OAuth。

### 2.2 计划调用的端点

| 端点 | 用途 | 默认页数 |
| --- | --- | --- |
| `GET /movies/trending` | 全网 trending 电影(7 天滚动) | 1 页 × 10 条 |
| `GET /movies/anticipated` | 期待值榜(基于 watchlist 加权) | 1 页 × 10 条 |
| `GET /movies/popular` | 长期热门(30 天) | 1 页 × 10 条 |
| `GET /shows/trending` | 剧集 trending | 1 页 × 10 条 |
| `GET /shows/anticipated` | 剧集期待值榜 | 1 页 × 10 条 |
| `GET /calendars/all/movies` | 未来 14 天电影日历 | — |
| `GET /calendars/all/shows` | 未来 14 天剧集日历 | — |

`fetch()` 默认会拉 `movies/trending` + `movies/anticipated` +
`shows/trending` + `shows/anticipated` 这 4 个,通过 `config.options.sections` 裁剪。

### 2.3 字段映射(预期)

Trakt 一条 movie dict 映射到 `Content`:

| Trakt 字段 | Content 字段 | 说明 |
| --- | --- | --- |
| `movie.ids.tmdb` | `tmdb_id` (int) | 跨源去重主键 |
| `movie.ids.imdb` | `imdb_id` (str) | 跨源去重副键 |
| `movie.ids.trakt` | `external_id` (str) | `(source, external_id)` 唯一 |
| `movie.title` | `title` (str) | 原样 |
| `movie.year` | `year` (int) | 原样 |
| `movie.overview` | `overview` (str) | 原样 |
| `movie.runtime` | (在 `raw_data` 里) | 分钟,本任务不下沉 |
| `movie.rating` (0-10) | `vote_average` (float) | 原样 |
| `movie.genres` (list[str]) | `genres` (JSON) | 原样 |
| `movie.released` (`YYYY-MM-DD`) | `release_date` (str) | 原样 |
| 整个 dict | `raw_data` (JSON) | 原样,便于跨源去重 / 字段回溯 |
| `watchers` / `list_count` / `plays` (榜单字段) | (在 `raw_data` 里) | 本任务不下沉,留作"为什么这条上榜"的诊断 |
| – | `source` | 硬编码 `"trakt"` |
| – | `type` | `"movie"` / `"tv"`,看 endpoint |

### 2.4 限速

Trakt 官方对 GET 限 1000 req/5 min(约 3.3 req/s),POST 更严。
本适配器计划保守按 **4 req/s** 全局限速,跟 TMDB / TVDB 保持一致。
`asyncio.Semaphore` + sliding window(参考 `tvdb.py` 的 `_acquire_rate_slot`)。

### 2.5 重试

对 5xx / 429 / 超时用 tenacity 重试 3 次(指数退避 1s/2s/4s);
429 严格遵守 `Retry-After` header。

---

## 3. CLI 用法(当前)

```bash
# 跑 trakt 占位(返回空,不报错)
python -m cineradar run-once --source trakt

# all + mock-data 时 trakt 被自动跳过
python -m cineradar run-once --source all --notifier console --mock-data
# [INFO] mock 模式下跳过了 1 个无 fixture 的 source: ['trakt']
```

> 当前真实实现尚未写出,`fetch()` 不发任何网络请求,
> 所以 TraktSource 在不接 API key 的情况下就能跑(空跑)。

---

## 4. 配置覆盖(为未来准备)

`config/default.yaml`:

```yaml
sources:
  trakt:
    enabled: true          # 默认开;无 API key 时 fetch 仍返回 []
    type: movie
    schedule: "0 11 * * *"
    options: {}            # 未来可填 sections / rate_limit / page_size
```

真实实现后,用户填 `.env` 加 `TRAKT_CLIENT_ID` / `TRAKT_CLIENT_SECRET`,
无需改 YAML。

---

## 5. 错误处理(当前)

由于 `fetch()` 直接返回 `[]`,`run-once --source trakt` 不会触发任何错误,
但**也不会拉到任何内容** — 这是预期的占位行为。

如果将来 `TRAKT_CLIENT_ID` 缺失,实装后应在 `TraktSource.__init__` 抛
`SourceError`,CLI 会打清晰的错误消息并退出码 2(模式同 TMDB / TVDB)。

---

## 6. 相关链接

- Trakt API 文档: https://trakt.docs.apiary.io/
- OAuth 应用注册: https://trakt.tv/oauth/applications
- 端点索引: https://trakt.docs.apiary.io/#reference/movies
- 限速策略: https://trakt.docs.apiary.io/#introduction/rate-limiting
- 占位实现: `src/cineradar/sources/trakt.py`(70 行)
