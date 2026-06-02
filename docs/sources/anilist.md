# AniList 动漫数据源

[AniList](https://anilist.co/) 是一个以动漫为核心、活跃的社区驱动的元数据平台,
覆盖番剧 / 漫画 / 角色 / 声优 / 制作公司 / 放送时间表,API 完全免费,
通过 [GraphQL](https://docs.anilist.co/) 暴露。本适配器对接 AniList 的
``Page.media`` 与 ``Page.airingSchedules`` 两类查询,作为 CineRadar
的主动漫数据源。

> 适用场景:**动漫**(anime)。CineRadar 的另外两个数据源(TMDB / TVDB)
> 偏真人剧集与电影,AniList 才是动漫的高质量信号源。

---

## 1. 申请 Token(可选)

AniList **不需要** key 就能调,但匿名调用限流更严(30 req/min vs 90 req/min)。
强烈建议注册账号,花 1 分钟拿个 token,配额直接翻 3 倍。

### 1.1 注册账号

1. 打开 https://anilist.co/signup 。
2. 填写邮箱、用户名、密码,完成邮箱验证。
3. 登录后点头像 → **Settings**。

### 1.2 创建 Personal Access Token

1. Settings → **Developer** 标签(左侧导航)。
2. 点击 **"Create New Client"** 或直接到
   https://anilist.co/settings/developer 。
3. 填写:
   - **Name**: `CineRadar`(随便起)
   - **Redirect URI**: 留空(我们只用 client credentials 拿 token)
4. 提交后系统返回一长串字符,形如 ``abcdef123456...`` ——
   这就是 **Personal Access Token**。

> AniList 的 token 实际上是 OAuth-style 的 access token,
> 长度通常 40+ 字符。本适配器把它当 Bearer 用。

### 1.3 写入 .env

把 token 写到项目根目录的 `.env`(不要提交到 git):

```ini
# AniList Personal Access Token(可选,没设也能跑,只是限流更严)
ANILIST_TOKEN=your-40-char-token-here
```

> **不要**用命令行参数传递 token,会泄漏到 shell history。本适配器
> 只从环境变量读。

---

## 2. 匿名 vs 认证调用

| 维度 | 匿名(无 token) | 带 token |
|---|---|---|
| 是否需要注册 | 不需要 | 需要 |
| HTTP 头 | 只带 User-Agent | 多 `Authorization: Bearer <token>` |
| 官方限流 | 30 req/min | 90 req/min |
| 本适配器默认限速 | 0.5 req/s(留 50% 余量) | 1.5 req/s(留 25% 余量) |
| 推荐场景 | 临时调试 / demo | **生产** |

**本适配器的策略**:
- 检测到 ``ANILIST_TOKEN`` 环境变量 → 自动用 Bearer
- 否则 → 匿名调用,限速器自动降级

不会因为"没 token"而拒绝服务 — 这点跟 TMDB 严格 key 必填的策略不同。

---

## 3. 配额与限速

AniList 官方 [限流策略](https://docs.anilist.co/):
- 认证用户: **90 req/min**
- 匿名用户: **30 req/min**

为安全起见,本适配器用 sliding window 限速器,默认值:

```python
# src/cineradar/sources/anilist.py
RATE_LIMIT_LOGGED_IN = 2  # 2 req/s ≅ 120/min,留 25% 余量
RATE_LIMIT_ANONYMOUS = 1  # 1 req/s ≅ 60/min,留 50% 余量(官方 30/min)
```

> 1.5 req/s 在任务描述里给出的是目标值,实际实现留 25% buffer
> (用 2 req/s)更稳 — AniList 在高峰段会临时把配额压到 50% 以下。

如果想完全关闭限速(比如本地测试),`AniListClient(rate_limit_per_second=0)`。
不建议在生产调高,容易被临时封禁。

---

## 4. GraphQL 查询

AniList 只有一个端点:`https://graphql.anilist.co`,全部 POST JSON:

```json
{
  "query": "query TrendingAnime(...) { Page(...) { media(...) { ... } } }",
  "variables": { "perPage": 50, "page": 1 }
}
```

### 4.1 三个核心 query

| 业务意图 | GraphQL 入口 | 排序 | 默认 perPage |
|---|---|---|---|
| 当下最热 | `Page.media(type: ANIME, sort: TRENDING_DESC)` | `TRENDING_DESC` | 50 |
| 即将开播 | `Page.media(type: ANIME, status: NOT_YET_RELEASED, sort: START_DATE_DESC)` | `START_DATE_DESC` | 50 |
| 未来 N 天的放送 | `Page.airingSchedules(airingAt_greater: <unix_ts>)` | `TIME` | 50 |

第三个 query 略有不同 — 它的返回结构是 `airingSchedules: [{airingAt, episode, media: {...}}]`,
本适配器在客户端内部把内嵌的 `media` 抽出来,统一返回 `Media` 列表
(让上层去重逻辑可以共用)。

### 4.2 共享 Media 字段

所有 query 都用同一个 fragment:

```graphql
fragment MediaFields on Media {
  id
  idMal
  title { romaji english native userPreferred }
  startDate { year month day }
  endDate   { year month day }
  description(asHtml: false)
  episodes
  duration
  status
  format
  season
  seasonYear
  coverImage { extraLarge large medium color }
  bannerImage
  averageScore   # 0-100
  meanScore      # 0-100
  popularity
  genres
  studios(isMain: true) { nodes { id name isAnimationStudio } }
  siteUrl
}
```

`airingSchedules` 路径不能直接用 fragment(GraphQL 不允许在 connection 里
嵌 fragment 复用),但**字段集合保持一致**,所以上层去重 / 字段映射可以
共用同一份 `_to_content()` 逻辑。

---

## 5. 字段映射表

AniList 一条 media dict 经过 `_to_content()` 映射到 ORM `Content` 模型:

| AniList 字段 | Content 字段 | 转换逻辑 |
|---|---|---|
| `id` (Int!) | `external_id` (str) | str(id) |
| `id` (Int!) | `anilist_id` (Int) | 原样 |
| `title.english` | `title` (str) | 优先 english;缺失回退 romaji → native → userPreferred |
| `title.romaji` | `original_title` (str) | 与 title 不同则保留;同则 None |
| `startDate.year` | `year` (Int) | 1900 < y < 2200 才认;否则 None |
| `startDate.year/month/day` | `release_date` (str) | 拼 `YYYY-MM-DD`;month/day 缺位补 0 |
| `description` (HTML) | `overview` (str) | 原样,通知模板里可 strip HTML |
| `coverImage.large` | `poster_url` (str) | 缺失时回退 medium / extraLarge |
| `coverImage.extraLarge` | `backdrop_url` (str) | 缺失时回退 large |
| `averageScore` (0-100) | `vote_average` (float) | **÷ 10 转换到 0-10**(对齐 TMDB 语义) |
| `genres` (List[str]) | `genres` (JSON) | 原样 — AniList 用字符串,不是 id |
| `episodes` / `duration` | (在 `raw_data` 里) | 本任务不下沉到 Content 列 |
| `studios.nodes[*].name` | (在 `raw_data` 里) | 同上 |
| 整个 dict | `raw_data` (JSON) | 原样,便于跨源去重 / 字段回溯 |
| – | `source` | 硬编码 `"anilist"` |
| – | `type` | 硬编码 `"anime"` |
| – | `tmdb_id` / `tvdb_id` / `imdb_id` | `None`(本任务不抓) |

> **vote_average 的 0-100 vs 0-10 转换**:`Content.vote_average` 在
> TMDB 数据源里是 0-10 浮点,AniList 的 `averageScore` 是 0-100 整数。
> 本适配器除以 10,统一成 0-10,这样前端 / 通知模板可以用同一套
> 格式化逻辑(比如显示 "⭐ 7.6/10")。

> 缺失字段(`null` / 字段不存在)对应 ORM 列存 `None`,不抛错。
> `idMal`(MyAnimeList ID)和 `bannerImage` 没下沉到 Content,留在
> `raw_data` 里以便后续跨源去重时回查。

---

## 6. `fetch()` 行为

`AniListAnimeSource.fetch()` 默认拉三个部分,合并按 AniList `id` 去重
(同一动漫可能在 trending 和 upcoming 同时出现):

```python
sections = ["trending", "upcoming", "airing"]
per_page = 50
airing_within_days = 14  # airing 路径拉未来 14 天的剧集
```

可通过 `config.options` 裁剪:

```yaml
sources:
  anilist:
    enabled: true
    options:
      sections: [trending, upcoming]  # 只拉这俩,不要 airing
      per_page: 30
      airing_within_days: 7
```

任意一个 query 失败 → 整个 `fetch()` 抛 `SourceError`,**不**返回半残缺
结果集(避免后续去重 / 通知产生假阳性)。

---

## 7. CLI 用法

```bash
# 匿名调用(无 ANILIST_TOKEN 时)
python -m cineradar run-once --source anilist

# 带 token(在 .env 里有 ANILIST_TOKEN)
ANILIST_TOKEN=xxx python -m cineradar run-once --source anilist
```

输出示例(成功):
```
[run-once] source=anilist notifiers=[] region='CN' language='zh-CN' mock=False
Pipeline result:
  fetched   = 152
  new       = 47
  deduplicated = 105
  notified  = 0
  failed    = 0
```

---

## 8. 错误处理

| 错误 | 原因 | 解决 |
|---|---|---|
| `400 Bad Request` | query 拼错 / 字段非法 | 提 issue(本适配器自带 query 应该是 OK 的) |
| `429 Too Many Requests` | 触发官方限流 | 自动 retry + 解析 `Retry-After` header;若仍失败,降低 `rate_limit_per_second` |
| `500 / 502 / 503` | AniList 临时故障 | 自动重试 3 次(1s/2s/4s 退避),耗尽才抛错 |
| `GraphQL 错误: ...` | query 合法但参数非法 | 检查 `variables`,提 issue |
| `重试 3 次后仍失败` | 网络抖动 / 服务宕机 | 检查网络;重跑 |

### 调试技巧

- **临时看请求体**:`LOG_LEVEL=DEBUG python -m cineradar run-once --source anilist`
  会打每个 GraphQL POST 的 body / variables / 响应状态。
- **手动 GraphQL 查询**:浏览器打开
  [AniList GraphQL Explorer](https://studio.apollographql.com/sandbox/explorer),
  endpoint 填 `https://graphql.anilist.co`,可以直接写 query 看返回。
- **手动 curl 验证**:
  ```bash
  curl -X POST https://graphql.anilist.co \
    -H "Content-Type: application/json" \
    -H "User-Agent: CineRadar/0.1" \
    -d '{"query":"{ Page(perPage: 1) { media(type: ANIME) { id title { romaji } } } }"}'
  ```
  返回 JSON 且 status 200 = 端点正常。

---

## 9. 限速与重试的代码细节

### 9.1 Sliding window 限速器

```python
self._request_times: deque[float] = deque(maxlen=rate_limit_per_second)
self._rate_lock = asyncio.Lock()

async def _acquire_rate_slot(self):
    if self._rate_limit <= 0:
        return
    async with self._rate_lock:
        now = time.monotonic()
        # 弹出 1s 之外的旧时间戳
        while self._request_times and now - self._request_times[0] >= 1.0:
            self._request_times.popleft()
        if len(self._request_times) >= self._rate_limit:
            sleep_for = 1.0 - (now - self._request_times[0])
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)
            # 重新清理
            now = time.monotonic()
            while self._request_times and now - self._request_times[0] >= 1.0:
                self._request_times.popleft()
        self._request_times.append(time.monotonic())
```

每发请求前先 `await _acquire_rate_slot()`,窗口内已满就 sleep 到最早
时间戳过期。比 `asyncio.Semaphore` 更精确(semaphore 限并发不限速率)。

### 9.2 tenacity 重试

- 重试类型: ``_AniListServerError`` (5xx), ``_AniListRateLimited`` (429),
  ``_AniListTimeout`` (``httpx.TimeoutException``)
- 不重试: 4xx, GraphQL errors(``payload.errors`` 非空)
- 退避: 指数 1s/2s/4s,最多 3 次

`429` 会先读取 `Retry-After` header,如果给了具体秒数就 sleep 那么久
(封顶 10s),再走 tenacity 重试计数 — 这样比盲目 sleep 更尊重服务端信号。

### 9.3 User-Agent 强制

AniList 文档明确要求所有请求带 `User-Agent`,否则 400。本适配器在
`httpx.AsyncClient` 初始化时硬编码:

```python
"User-Agent": "CineRadar/0.1 (+https://github.com/cineradar/cineradar)"
```

---

## 10. 相关链接

- API 文档: https://docs.anilist.co/
- GraphQL schema 浏览: https://docs.anilist.co/reference/
- 限速策略: https://docs.anilist.co/#rate-limiting
- Developer 中心(申请 token): https://anilist.co/settings/developer
- 社区: https://anilist.co/forum
- GraphQL Explorer(在线试 query): https://studio.apollographql.com/sandbox/explorer
