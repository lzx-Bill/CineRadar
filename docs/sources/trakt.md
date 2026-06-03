# Trakt 数据源

> 状态:🟢 **v0.7 实装完成**。OAuth2 client credentials 流程 + 3 个榜单端点 +
> fixture 模式 + 完整测试覆盖。

Trakt([trakt.tv](https://trakt.tv/))是社区驱动的影视追踪服务,
提供 trending / anticipated / popular / watchlist / calendar 等多类榜单。
本适配器在 CineRadar 里作为**全网补充位** — TMDB / TVDB / AniList 覆盖不到的
社区口碑维度(榜单排名、watchers 数、清单推荐)由 Trakt 提供。

---

## 1. 实装状态

`src/cineradar/sources/trakt.py` 提供两个公开的类:

```python
@register_source
class TraktSource(SourceBase):
    """真实数据源 — fetch() 调 Trakt API 并转换。"""
    name: ClassVar[str] = "trakt"

@register_source
class TraktFixtureSource(SourceBase):
    """从 fixtures/trakt_movies.json 读 mock 数据(--mock-data 用)。"""
    name: ClassVar[str] = "trakt_fixture"
```

行为:

- `python -m cineradar list-sources` → 看到 `trakt` + `trakt_fixture` 都已注册
- `python -m cineradar run-once --source trakt --notifier console --mock-data`
  → 走 fixture,8 条 mock 电影拉取 + 通知
- `python -m cineradar run-once --source trakt` (真实模式,无 API key)
  → 退出码 2 + 清晰错误提示(跟 TMDB / TVDB 行为一致)
- `python -m cineradar run-once --source trakt --notifier console`
  (真实模式,有 API key) → 调真实 API,合并 trending + popular 去重后通知

---

## 2. 认证 — OAuth2 client credentials 流程

### 2.1 为什么用 client credentials 而不是 device flow

| 维度 | Client Credentials | Device Flow |
| --- | --- | --- |
| 适用场景 | server-to-server,只读公开数据 | 用户授权读取个人数据 |
| 用户参与 | **不需要** | 需要在浏览器二次确认 |
| Token 管理 | 一个 access_token,无 refresh | access + refresh,需轮换 |
| Trakt 适用范围 | trending / popular / anticipated / calendars | 用户的 watchlist / 历史 |
| 本适配器场景 | ✅ 完全够用 | ❌ 复杂度无收益 |

本适配器只拉公开榜单,**不需要任何 user 上下文**;client credentials 流程
最简单、最稳定、不增加任何用户负担。

### 2.2 申请步骤

1. 登录 Trakt → 访问 https://trakt.tv/oauth/applications/new
2. 填写应用名(随便,例 "CineRadar-personal")→ 提交
3. 在应用详情页拿到 `Client ID` 和 `Client Secret`
4. 填到 `.env`:

```ini
# .env
TRAKT_CLIENT_ID=your-trakt-client-id
TRAKT_CLIENT_SECRET=your-trakt-client-secret
```

### 2.3 Token 缓存

OAuth2 token 24h 有效。本客户端:

- **内存缓存**:同一进程内 23h 提前续约(避免边界过期)
- **磁盘缓存**:`data/trakt_token.json`,跨进程复用
  - 启动时尝试加载;过期则忽略
  - 拿到新 token 后立即写盘
- **锁内串行化**:`_auth_lock` 防止多协程同时去拿 token
- **401 处理**:token 真的失效时清缓存,业务错误不重试(让用户排查凭据)

---

## 3. 端点

| 端点 | 用途 | 默认页数 |
| --- | --- | --- |
| `GET /movies/trending` | 全网 trending 电影(7 天滚动) | limit=20 |
| `GET /movies/popular` | 长期热门(30 天) | limit=20 |
| `GET /movies/anticipated` | 期待值榜(基于 watchlist 加权) | optional |

`TraktSource.fetch()` 默认合并 `trending` + `popular`,通过
`config.sources.trakt.options.sections` 裁剪(可加 `anticipated`)。

---

## 4. 字段映射

Trakt 的一条 item dict(`/movies/trending` 返回的是
`{"watchers": int, "movie": {...}}`,antipated / popular 是直接 movie 对象)
映射到 `Content`:

| Trakt 字段 | Content 字段 | 说明 |
| --- | --- | --- |
| `movie.ids.trakt` | `external_id` (str) | `(source, external_id)` 唯一 |
| `movie.ids.tmdb`  | `tmdb_id` (int) | 跨源去重主键 — TMDB fixture 里的同 id 会被合并 |
| `movie.ids.imdb`  | `imdb_id` (str) | 跨源去重副键 |
| `movie.title`     | `title` (str) | 原样 |
| `movie.year`      | `year` (int) | 原样;缺则从 `released` 抽前 4 位 |
| `movie.overview`  | `overview` (str) | 原样 |
| `movie.released`  | `release_date` (str) | 原样 |
| `movie.rating`    | `vote_average` (0-10) | 原样 |
| `movie.genres`    | `genres` (list[str]) | Trakt 用 slug 形式(例 "sci-fi") |
| `movie.runtime`   | (在 `raw_data` 里) | 分钟,本任务不下沉 |
| 整个 `item`        | `raw_data` (JSON) | 保留 watchers / plays / list_count 等榜单字段 |
| – | `source` | 硬编码 `"trakt"` |
| – | `type` | 硬编码 `"movie"`(本版本只调 movies 端点) |

跨源去重示例:Trakt 拿到 `tmdb_id=603` 的电影,而 TMDB fixture 里同 id
的电影已经在库里,`Deduplicator.upsert` 会按 `tmdb_id` 命中,
调用 `merge_contents` 合并两条记录(取最高 vote_average、最长 overview、跨源 ID 并集等)。

---

## 5. 限速

Trakt 官方对 GET 限 1000 req/5 min(约 3.3 req/s);带 POST 的限速更严。
本适配器保守按 **4 req/s** 全局限速,跟 TMDB / TVDB 保持一致 —
留 1.2x 余量,且不 burst 把 5min 窗口打爆。

实现:`asyncio.Lock` + sliding window(参考 `tvdb.py` 的
`_acquire_rate_slot`)— 队列记最近 1s 内的时间戳,满了 sleep 到最早
一个时间戳的 1s 之后。

测试覆盖:`tests/test_source_trakt.py::TestRateLimit::test_burst_is_throttled`
(8 个并发请求,限速 4/s,验证至少 1s 完成)。

---

## 6. 重试

对 5xx / 超时 / 429 用 `tenacity` 重试 3 次:

| 状态 | 行为 |
| --- | --- |
| 5xx (500-599) | 重试,指数退避 1s / 2s / 4s |
| 超时 (`httpx.TimeoutException` / `HTTPError`) | 重试,指数退避 |
| 429 限流 | 重试,**严格遵守 `Retry-After` 头**(秒数) |
| 401 Unauthorized | 不重试(语义错误,清 token 缓存) |
| 4xx (非 401 / 429) | 不重试,直接抛 `SourceError` |

测试覆盖:`tests/test_source_trakt.py::TestRetry`:
- 5xx 后 success
- 5xx 耗尽 → SourceError
- 429 + Retry-After=0 → 重试 1 次后 success
- 4xx 不重试
- 超时耗尽 → SourceError

---

## 7. CLI 用法

```bash
# 1) 真实模式(需要 TRAKT_CLIENT_ID + TRAKT_CLIENT_SECRET)
uv run python -m cineradar run-once --source trakt --notifier console

# 2) Mock 模式(无 API key,走 fixture)
uv run python -m cineradar run-once --source trakt --notifier console --mock-data

# 3) Mock + 全部 source(all 模式下 trakt 也走 fixture)
uv run python -m cineradar run-once --source all --notifier console --mock-data

# 4) 多源 + 跨源去重(同 id 在 trakt 和 tmdb fixture 里都会被合并)
uv run python -m cineradar run-once --source trakt --source tmdb --mock-data
```

退出码:

| 场景 | 退出码 |
| --- | --- |
| 全部成功 | 0 |
| 真实模式无 API key | 2(配置缺失) |
| API 5xx 耗尽 / 网络断 | 1(运行时失败) |

---

## 8. 配置覆盖

`config/default.yaml`:

```yaml
sources:
  trakt:
    enabled: false                       # raw intent — 默认不要让无 key 环境报 exit 2
    enabled_mode: auto                   # auto/always/never:auto = 运行时检查凭据再决定
    type: movie
    schedule: "0 11 * * *"
    client_id_env: TRAKT_CLIENT_ID
    client_secret_env: TRAKT_CLIENT_SECRET
    options:
      limit: 20
      sections: [trending, popular]   # 可加 anticipated
```

在 `config/local.yaml` 里覆盖 `limit` / `sections` / `enabled_mode`,无需改 `.env`。
填好 `.env` 即可启用真实 API。

### 8.1 `enabled_mode` 三种模式(P1#6)

| 模式 | 行为 | 典型用法 |
| --- | --- | --- |
| `auto` (默认) | 启动时检查 `TRAKT_CLIENT_ID` / `TRAKT_CLIENT_SECRET` 是否都设;**都设** → 视为 enabled;**任一缺失** → `run-once` 跳过 + WARN,exit 0 | CI / 容器环境(没 key 时 `--source all` 不会因为 Trakt 缺凭据报 exit 2) |
| `always` | 强制 enabled=True;CLI 会照常构造 `TraktSource`,无 key 时由 `TraktSource.from_env()` 抛 `SourceError` → exit 2(用户自负责) | 临时调试:用户**明确**知道 key 不可用也要看错误链 |
| `never` | 强制 enabled=False;CLI 静默跳过,无 WARN | 单源项目 / 长期不再用 Trakt |

`auto` 模式示例输出(无 key):

```bash
$ python -m cineradar run-once --source all
[INFO] --source all 展开为: ['tmdb', 'tvdb', 'anilist']
[WARN] --source 'trakt' 在 enabled_mode=auto 下不可用:sources.trakt 缺少必需环境变量: TRAKT_CLIENT_ID, TRAKT_CLIENT_SECRET。设置后重试,或把 enabled_mode 改成 'never'。
[INFO] 1 个 source 因 enabled_mode=auto 且缺凭据 / 配置被跳过:['trakt']

Pipeline result:
  ... (tmdb / tvdb / anilist 的结果)
```

退出码 0 — Trakt 缺 key 是**预期**状态,不算错误。

---

## 9. 错误处理总结

| 错误 | 抛错 | 重试 |
| --- | --- | --- |
| 缺 `client_id` / `client_secret` | `SourceError` | 不重试 |
| 401 (凭据错 / token 失效) | `SourceError` | 不重试 + 清缓存 |
| 4xx (其他) | `SourceError` | 不重试 |
| 5xx 耗尽 | `SourceError("重试 3 次后仍失败")` | 3 次指数退避 |
| 429 耗尽 | `SourceError("限流 3 次后仍失败")` | 3 次 + Retry-After |
| 超时耗尽 | `SourceError("重试 3 次后仍失败")` | 3 次指数退避 |

任意 source 失败都会被 `ContentPipeline` 隔离 — 该 source 进 `errors` 列表,
其他 source 继续。

---

## 10. 相关链接

- Trakt API 文档: https://trakt.docs.apiary.io/
- OAuth 应用注册: https://trakt.tv/oauth/applications/new
- 端点索引: https://trakt.docs.apiary.io/#reference/movies
- 限速策略: https://trakt.docs.apiary.io/#introduction/rate-limiting
- 实装: `src/cineradar/sources/trakt.py`(754 行)
- 测试: `tests/test_source_trakt.py`(34 用例)
- Fixture: `src/cineradar/fixtures/trakt_movies.json`(8 条 mock 电影)
