# TVDB 剧集数据源

TVDB([TheTVDB](https://thetvdb.com))是全球最大的开放剧集(电视剧 / 动漫)元数据库,
由社区维护,数据覆盖剧集详情 / 季 / 集 / 演员 / 海报 / 网络 / 评分。本适配器对接
TVDB v4 REST API,拉取过去 24h 内有更新的剧集,作为 CineRadar 的主**剧集**源
(电影由 TMDB 负责)。

> **重要**:TVDB v4 API **必须订阅 Patron 才能使用**。免费用户只能拿到旧版 v1
> API key,而 v4 强依赖 Patron 订阅的 PIN。本适配器**只支持 v4**,
> 所以配置 TVDB 之前先订阅。

---

## 1. 申请 API Key + PIN

### 1.1 注册账号

1. 打开 https://thetvdb.com/signup 。
2. 填写邮箱 + 密码,验证邮箱。
3. 登录。

### 1.2 订阅 Patron(必需)

TVDB v4 **仅对付费 Patron 用户开放**:

1. 打开 https://thetvdb.com/patron 。
2. 选择订阅档(**Patreon Bronze $3/月** 即可,够个人使用)。
3. 用 Patreon 账号授权 TVDB 关联。

> 免费账号会拿到 v1 API key,但 v1 在 2024-10 已经关闭。本适配器不会用 v1。

### 1.3 申请 API Key

1. 关联 Patreon 后,打开 https://thetvdb.com/api-information 。
2. 顶部显示项目级 **API Key**(32 位 hex 字符串)→ 复制到 `TVDB_API_KEY`。
3. 左侧菜单 **My Profile** → **API Information** 标签 → 找到 **Subscription Pin**
   (8 位数字)→ 复制到 `TVDB_PIN`。

![TVDB API 信息页](placeholder-tvdb-api-page.png)

### 1.4 写入 .env

```ini
# 项目级 API key(在 https://thetvdb.com/api-information 申请)
TVDB_API_KEY=abc123def456...
# Patron 订阅 pin(在 My Profile → API Information)
TVDB_PIN=12345678
```

---

## 2. JWT 认证流程

TVDB v4 API 用 **JWT Bearer Token** 鉴权,完整流程:

```
+----------------+     POST /v4/login           +---------------+
|                |  {"apikey": "...",           |               |
|  CineRadar     |   "pin": "..."}              |  TVDB v4 API  |
|  TVDBClient    | ---------------------------> |               |
|                | <--------------------------- |               |
+----------------+   {"data": {"token":         +---------------+
                       "eyJhbGciOiJ..."}}        (24h 有效)
```

1. **首次请求**:TVDBClient 调 `POST /v4/login` 提交 `{apikey, pin}`,
   拿到 JWT(返回字段 `data.token`)。
2. **缓存**:JWT 内存缓存,有效期 23h(默认,提前 1h 续约,避免边界超时)。
3. **业务请求**:所有 GET 端点带 `Authorization: Bearer <token>`。
4. **过期 / 401**:自动重新登录拿新 token;业务 401(非 429)直接抛错让用户检查
   apikey / pin 是否失效。

> 每次拉数据**只登录一次**(N 个请求共享 1 个 token),不会消耗额外配额。

---

## 3. 配额限制

TVDB 官方限制 **100 req/min**(~1.67 req/s)。本适配器保守地按 **全局 4 req/s**
发送 — 即每个 1s 窗口只发 ~1 个请求,留足余量,避免 burst 把 100/min 配额打爆。

对 CineRadar 的典型使用场景来说,4 req/s 完全够用:

- 1 次 `run-once --source tvdb` 默认:
  1. 1 个 `POST /v4/login`
  2. 1 个 `GET /updateseries` → 拿到 ~50-200 个 series id
  3. 1 个 `GET /series/{id}/extended` / 剧(默认 `max_series=200`)
  4. 共 **~201 个请求** → 大约 **50 秒跑完**

如果想提升频率(比如服务器有专人维护),可以构造
`TVDBClient(rate_limit_per_second=N)`,但**不建议超过 10**,否则容易被临时封禁。

---

## 4. 端点说明

| 端点 | 方法 | 影响参数 | 用途 |
|---|---|---|---|
| `/v4/login` | POST | `{apikey, pin}` | 拿 JWT(24h) |
| `/v4/updateseries?since=ts&type=episodes` | GET | `since` (Unix 秒), `type` (episodes/series/people/companies) | 拉过去一段时间内有更新的 series ID 列表 |
| `/v4/series/{id}/extended` | GET | `id` | 单部剧的完整详情(overview / network / genre / runtime / status / image) |
| `/v4/series/{id}/seasons/{type}` | GET | `id`, `type` (default / dvd / absolute / alternate) | 单部剧的所有季 |
| `/v4/episodes/{id}/extended` | GET | `id` | 单集详情 |
| `/v4/search?query=...&type=series` | GET | `query`, `type`, `limit` | 按名字搜索剧集(供跨源 ID 补全) |

`fetch()` 默认会先调 `/updateseries`(24h 窗口,`type=episodes`),
拿到 series ID 列表后**逐个**调 `/series/{id}/extended` 拉详情。

---

## 5. 字段映射表

TVDB 一条 series dict(来自 `/series/{id}/extended`)经过 `_to_content()`
映射到 ORM `Content` 模型:

| TVDB 字段 | Content 字段 | 转换逻辑 |
|---|---|---|
| `id` (int) | `external_id` (str) | str(id) |
| `id` (int) | `tvdb_id` (int) | 原样 |
| `name` (str) | `title` (str) | 原样;空时 fallback 到 `nameTranslations` 第一项 |
| `originalName` (str) | `original_title` (str) | 原样 |
| `firstAired` (`YYYY-MM-DD`) | `release_date` (str) | 原样 |
| `firstAired` | `year` (int) | 取前 4 位转 int;非数字 / 缺失 → `None` |
| `overview` (str) | `overview` (str) | 原样 |
| `image` (`/banners/...jpg`) | `poster_url` | 拼成 `https://artworks.thetvdb.com/banners/...jpg` |
| `banner` | `backdrop_url` | 同上 |
| `siteRating` (float) | `vote_average` | 原样(TVDB 用 0-10 评分) |
| `genre` (list[{id, name}]) | `genres` (JSON) | 抽 `name` 字段成字符串列表;支持混合字符串格式 |
| `imdbId` (str, optional) | `imdb_id` (str) | 原样(便于跨源去重) |
| 整个 dict | `raw_data` (JSON) | 原样,便于字段回溯 |
| – | `source` | 硬编码 `"tvdb"` |
| – | `type` | 硬编码 `"tv"`(剧集) |
| – | `tmdb_id` / `anilist_id` | `None`(本任务不抓) |

> 缺失字段(`null` / 字段不存在)对应 ORM 列存 `None`,不抛错(除 `id` 和 `name`)。

---

## 6. CLI 用法

### 6.1 单次拉取(默认 24h)

```bash
# 默认拉过去 24h 内更新的剧集
python -m cineradar run-once --source tvdb

# 拉过去 3 天
python -m cineradar run-once --source tvdb --days-back 3

# 拉过去一周
python -m cineradar run-once --source tvdb --days-back 7
```

输出示例(成功):
```
[run-once] source=tvdb notifiers=[] region='None' language='zh-CN' days_back=1 mock=False
Pipeline result:
  fetched   = 47
  new       = 45
  deduplicated = 2
  filtered  = 0
  notified  = 0
  failed    = 0
```

### 6.2 缺配置的清晰错误

```bash
$ unset TVDB_API_KEY TVDB_PIN
$ python -m cineradar run-once --source tvdb
[ERROR] 构造 source 失败: 未检测到 TVDB 凭据。请在 .env 中设置 TVDB_API_KEY + TVDB_PIN(订阅 TVDB Patron 后才能拿到)。申请地址:https://thetvdb.com/api-information
$ echo $?
2
```

没有 stack trace,没有 Python 异常噪音,只看得到一条人话指引 + 退出码 2。

### 6.3 Options(在 `config/local.yaml` 里覆盖)

```yaml
sources:
  tvdb:
    enabled: true
    options:
      days_back: 1              # 拉过去 N 天(默认 1 = 24h)
      update_type: episodes     # episodes / series / people / companies
      max_series: 200           # 单次最多拉多少部剧详情(防 burst)
```

---

## 7. 重试与限速

| 错误 | 行为 |
|---|---|
| `200 OK` | 正常返回 |
| `4xx` (非 429) | 直接抛 `SourceError`,**不重试**(语义错误) |
| `429 Too Many Requests` | 解析 `Retry-After` 头,**sleep 头里指定秒数** 后重试,最多 3 次 |
| `5xx` (500/502/503/504) | 指数退避重试(1s/2s/4s),最多 3 次 |
| `Timeout` (httpx.TimeoutException) | 同上(指数退避) |
| 网络层异常(连接重置 / DNS 失败 / TLS 错误) | 同 Timeout 处理 |

### 调试技巧

- **看结构化日志**:`LOG_LEVEL=DEBUG python -m cineradar run-once --source tvdb` 会打每个 HTTP 请求。
- **手动验证 key**:
  ```bash
  curl -X POST https://api4.thetvdb.com/v4/login \
    -H "Content-Type: application/json" \
    -d '{"apikey": "你的KEY", "pin": "你的PIN"}'
  ```
  返回 `{"status": "success", "data": {"token": "..."}}` = key 正常。
- **验证 token**:
  ```bash
  curl https://api4.thetvdb.com/v4/series/81189/extended \
    -H "Authorization: Bearer <上一步拿到的token>"
  ```
  返回剧集详情 = 全链路正常。

---

## 8. 常见错误排查

| 错误 | 原因 | 解决 |
|---|---|---|
| `未检测到 TVDB 凭据` | 缺 `TVDB_API_KEY` / `TVDB_PIN` | 按 §1 申请并写入 `.env` |
| `登录失败 401` | API key 错 / PIN 错 / 订阅失效 | 重新去 https://thetvdb.com/api-information 复制;检查 Patreon 订阅是否过期 |
| `登录失败 403` | 还没订阅 Patron | TVDB v4 强依赖 Patron,先订阅 |
| `限流 N 次后仍失败` | 持续被 429 | 调小 `rate_limit_per_second`(默认 4 已很保守) |
| `重试 N 次后仍失败` | 网络问题 / TVDB 持续 5xx | 检查网络;重跑;若 TVDB 抽风,等 5 分钟再试 |
| `JWT 缓存 401 Unauthorized` | 服务端签名变更 / token 失效 | 本适配器会清缓存重登;若持续报错,删除 `.tvdb_jwt`(内存态)并重跑 |

---

## 9. 相关链接

- API 文档: https://thetvdb.github.io/v4-api/
- 更新端点: https://thetvdb.github.io/v4-api/#/Updates/getUpdateseries
- Series 端点: https://thetvdb.github.io/v4-api/#/Series/getSeriesIdExtended
- 错误码定义: https://thetvdb.github.io/v4-api/#/Errors
- Artwork CDN: `https://artworks.thetvdb.com{path}`(path 在 series 响应里以 `/banners/...` 开头)
