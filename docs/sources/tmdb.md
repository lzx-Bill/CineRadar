# TMDB 电影数据源

TMDB([The Movie Database](https://www.themoviedb.org/))是全球最大的开放电影数据库之一,
由社区维护,数据覆盖电影 / 剧集 / 演员 / 海报 / 评分,API 免费。本适配器对接 TMDB v3 REST API
拉取新片 / 热门 / 趋势数据,作为 CineRadar 的主电影源。

---

## 1. 申请 API Key

### 1.1 注册账号

1. 打开 https://www.themoviedb.org/signup 。
2. 填写用户名、邮箱、密码,完成邮箱验证。
3. 登录后,点头像 → **Settings** → 左侧 **API**。

   ![TMDB Settings API](placeholder-api-page.png)

### 1.2 申请 API Key(v3)

1. 在 **API** 页面点击 **"Request an API Key"** 链接(每个账号只能申请一次,通常几秒内通过)。
2. 选择用途:**Personal / Non-Commercial** 即可(勾选对应的 Type of Use)。
3. 填写应用信息:
   - **Application Name**: `CineRadar`(随便起)
   - **Application URL**: 你的 GitHub 仓库或 `http://localhost`
   - **Application Summary**: 一句话说明,例如 "Track new movies and notify via Telegram/Feishu"
4. 同意条款,提交。
5. 系统返回两把 key:
   - **API Key (v3 auth)**: 32 位 hex 字符串(本适配器主用)
   - **API Read Access Token (v4 auth)**: 以 `eyJ` 开头的 JWT(本适配器备选)

![TMDB API Key 示例](placeholder-api-key.png)

### 1.3 写入 .env

把 key 写到项目根目录的 `.env`(不要提交到 git):

```ini
# v3 key(简单场景够用)
TMDB_API_KEY=abc123def456...

# v4 token(推荐,权限更稳)
TMDB_BEARER_TOKEN=eyJhbGciOiJIUzI1NiJ9.eyJhdWQiOiJhYmMxMjNkZWY...
```

> **不要**用命令行参数传递 key,会泄漏到 shell history(`history` 命令、CI 日志、
> 进程列表都能看到)。本适配器只从环境变量读。

---

## 2. v3 Key vs v4 Token

| 维度 | v3 API Key | v4 Read Access Token |
|---|---|---|
| 形式 | 32 位 hex,例 `c0c11b22...` | JWT,例 `eyJhbGciOi...` |
| 传递方式 | query string `?api_key=...` | HTTP header `Authorization: Bearer ...` |
| 权限 | 同等访问 `/3` 下所有读端点 | 同等 + 部分新增端点 |
| 失效可能 | 偶发限流或地区屏蔽 | 长期有效,极少失效 |
| 推荐 | 个人 / Demo | **生产环境** |

**本适配器的策略**:
- 如果 `TMDB_BEARER_TOKEN` 非空,优先用 v4(Bearer header)
- 否则 fallback 到 v3(`api_key` query)
- 两者都给也无害,只用 Bearer

---

## 3. 配额限制

TMDB 官方限制大约 **50 req/s / 40 req/10s**([文档](https://developer.themoviedb.org/docs/rate-limiting))。

为安全起见,本适配器默认 **全局 4 req/s**(可通过构造参数调整,详见源代码)。
对个人项目来说,4 req/s 完全够用 — CineRadar 单次 `fetch` 只发 4 个请求(每个端点一次),
1 秒内就能跑完。

如果想提升频率,修改 `TMDBClient(rate_limit_per_second=N)` 的 `N` 参数,但**不建议**超过 10,
否则容易被临时封禁。

---

## 4. 字段映射表

TMDB 一条 movie dict 经过 `_to_content()` 映射到 ORM `Content` 模型:

| TMDB 字段 | Content 字段 | 转换逻辑 |
|---|---|---|
| `id` (int) | `external_id` (str) | str(id) |
| `id` (int) | `tmdb_id` (int) | 原样 |
| `title` (str) | `title` (str) | 原样;空时 fallback 到 `original_title` |
| `original_title` (str) | `original_title` (str) | 原样 |
| `release_date` (`YYYY-MM-DD`) | `release_date` (str) | 原样 |
| `release_date` | `year` (int) | 取前 4 位转 int;非数字 / 缺失 → `None` |
| `overview` (str) | `overview` (str) | 原样 |
| `poster_path` (`/abc.jpg`) | `poster_url` | 拼成 `https://image.tmdb.org/t/p/w500/abc.jpg` |
| `backdrop_path` | `backdrop_url` | 同上 |
| `vote_average` (float) | `vote_average` | 原样 |
| `genre_ids` (list[int]) | `genres` (JSON) | 暂存 ID 列表;后续可查 `/genre/movie/list` 替换为中文名 |
| 整个 dict | `raw_data` (JSON) | 原样,便于跨源去重 / 字段回溯 |
| – | `source` | 硬编码 `"tmdb"` |
| – | `type` | 硬编码 `"movie"` |
| – | `tvdb_id` / `anilist_id` / `imdb_id` | `None`(本任务不抓) |

> 缺失字段(`null` / 字段不存在)对应 ORM 列存 `None`,不抛错。

---

## 5. 端点说明

| 端点 | 方法 | 影响参数 | 返回字段数 |
|---|---|---|---|
| `/movie/upcoming` | `get_upcoming` | `region`, `language` | 20 |
| `/movie/now_playing` | `get_now_playing` | `region`, `language` | 20 |
| `/movie/popular` | `get_popular` | `language` | 20 |
| `/trending/movie/week` | `get_trending` | `time_window` (day/week), `language` | 20 |

`fetch()` 默认会拉全部 4 个端点,合并后按 TMDB id 去重(单个电影可能同时出现在
"upcoming" 和 "now_playing" 里)。

通过 `config.options.sections` 可裁剪:
```yaml
sources:
  tmdb:
    options:
      sections: [popular, trending]   # 只拉这俩
      region: CN
      language: zh-CN
      trending_window: day
```

---

## 6. CLI 用法

### 6.1 单次拉取

```bash
# 中国大陆 + 简体中文(默认)
python -m cineradar run-once --source tmdb

# 日本区 + 日语
python -m cineradar run-once --source tmdb --region JP --language ja-JP
```

输出示例(成功):
```
[run-once] source=tmdb region='CN' language='zh-CN' notifiers=[]
[OK] 拉到 47 条内容:
  - [tmdb:27205] Inception (2010)
  - [tmdb:603] The Matrix (1999)
  ...
```

### 6.2 缺 key 的清晰错误

```bash
$ unset TMDB_API_KEY TMDB_BEARER_TOKEN
$ python -m cineradar run-once --source tmdb
[ERROR] 未检测到 TMDB 凭据。请设置 TMDB_API_KEY 环境变量或 v4 token。申请地址:https://www.themoviedb.org/settings/api
$ echo $?
2
```

没有 stack trace,没有 Python 异常噪音,只看得到一条人话指引 + 退出码 2。

---

## 7. 常见错误排查

| 错误 | 原因 | 解决 |
|---|---|---|
| `[ERROR] 未检测到 TMDB 凭据。...` | 缺 `TMDB_API_KEY` / `TMDB_BEARER_TOKEN` | 按 §1 申请并写入 `.env` |
| `401 Unauthorized` | key 失效或填错 | 重新去 https://www.themoviedb.org/settings/api 复制 |
| `404 Not Found` | 端点路径错(基本不会出现) | 提 issue |
| `429 Too Many Requests` | 触发官方限流 | 默认 4 req/s 已很保守;若仍触发,调小 `rate_limit_per_second` |
| `TIMEOUT 重试 3 次后仍失败` | 网络抖动 / VPN 抽风 | 检查网络;重跑 |
| `返回 500 / 502 / 503` | TMDB 临时故障 | 自动重试 3 次(1s/2s/4s 退避),最后才会抛错 |

### 调试技巧

- **看结构化日志**:`LOG_LEVEL=DEBUG python -m cineradar run-once --source tmdb` 会打每个 HTTP 请求的 query / header / 响应码。
- **单端点测**:临时把 `options.sections` 改成 `["popular"]`,把 4 个端点变成 1 个,排查更聚焦。
- **手动 curl 验证 key**:
  ```bash
  curl "https://api.themoviedb.org/3/movie/popular?api_key=$TMDB_API_KEY&language=zh-CN"
  ```
  返回 JSON 且 status 200 = key 正常。

---

## 8. 相关链接

- API 文档: https://developer.themoviedb.org/reference/intro/getting-started
- 端点索引: https://developer.themoviedb.org/reference
- 限速策略: https://developer.themoviedb.org/docs/rate-limiting
- 错误码: https://developer.themoviedb.org/docs/errors
- 图片 CDN 说明: `https://image.tmdb.org/t/p/{size}{path}`,size 可选 `w92/w154/w185/w342/w500/original`
