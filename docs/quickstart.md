# 5 分钟跑通 CineRadar

面向第一次接触 CineRadar 的读者,跟着下面 5 步走,5 分钟内把"拉新片 →
去重 → 通知"完整链路跑通。**不需要任何 API key** — 第 5 步直接用
内置 fixture 数据演示。

> 想跑真实数据(真去 TMDB / TVDB 拉新片)?看 [§ 真实数据源跑通](#真实数据源跑通)。

---

## 0. 环境要求

- **Python 3.11+**(项目用 `pydantic 2` 的 type narrowing 语法)
- [uv](https://docs.astral.sh/uv/)(推荐;也可换 `pip install -e .`)

---

## 1. 同步依赖

```bash
# 第一次 clone 后
cd cineradar
uv sync
```

`uv sync` 会自动建虚拟环境(`.venv/`)并装好所有依赖。验证:

```bash
$ uv run python -m cineradar --version
cineradar, version 0.2.0
```

---

## 2. 初始化数据库

```bash
$ uv run python -m cineradar init-db
OK: 数据库表已创建
```

> 这会在 `data/cineradar.db` 创建一个 SQLite 文件;
> 不想要时 `mavis-trash data/cineradar.db` 即可重置。
> `data/` 目录被 `.gitignore` 忽略,不会污染仓库。

`init-db` 创建两张表:
- `content` — 所有新片主表(跨源合并后的版本)
- `content_notified` — 通知发送历史(24h 去重窗口依据)

---

## 3. 看看已注册的数据源

```bash
$ uv run python -m cineradar list-sources

=== 已注册数据源 ===
  - anilist
  - anilist_fixture
  - rss
  - rss_fixture
  - tmdb
  - tmdb_fixture
  - trakt
  - trakt_fixture
  - tvdb
  - tvdb_fixture
```

10 个 source:**5 个真实**(tmdb / tvdb / anilist / trakt / rss)
+ **5 个 fixture**(对应 `*_fixture` mock,跑 `--mock-data` 时用)。

---

## 4. 看看已注册的通知渠道

```bash
$ uv run python -m cineradar list-notifiers

=== 已注册通知渠道 ===
  - console
  - email
  - feishu
  - telegram
```

4 个 notifier:`console`(stdout,mock 用)/ `telegram` / `feishu` / `email`。

---

## 5. 跑一次完整 pipeline(mock 数据)

```bash
$ uv run python -m cineradar run-once \
    --source tmdb \
    --notifier console \
    --mock-data \
    --subscriptions config/empty_subscriptions.yaml
```

参数说明:
- `--source tmdb` — 用 tmdb 源
- `--notifier console` — 用 console notifier
- `--mock-data` — 把 `tmdb` 自动切到 `tmdb_fixture`(无需 API key)
- `--subscriptions config/empty_subscriptions.yaml` — 用空规则文件,
  让新内容**直接通过订阅过滤**,不挡掉 mock 数据(默认规则要求
  `year >= 2024`,会过滤掉 1999 年的《黑客帝国》)

预期输出(在 macOS / Linux 终端;Windows cmd 渲染稍有差异):

```
[run-once] sources=['tmdb_fixture'] notifiers=['console'] region=None language='zh-CN' days_back=1 mock=True subs=cli

┌─ 🎬 新片速递 ─────────────────────
│ 标题:黑客帝国 (1999)
│ 元数据:⭐ 7.5/10 | 📅 1999-03-31 | 🆔 TMDB:603
│ 简介:一名年轻的电脑黑客发现,现实世界实际上是由一个名为矩阵的计算机系统控制的。
└────────────────────────────────


┌─ 🎬 新片速递 ─────────────────────
│ 标题:盗梦空间 (2010)
│ 元数据:⭐ 8.4/10 | 📅 2010-07-15 | 🆔 TMDB:27205
│ 简介:道姆·柯布是一位技艺超群的窃贼,他擅长潜入他人梦境窃取秘密。...
└────────────────────────────────
... (共 7 张卡片)

2026-06-03T01:54:08 [info     ] pipeline.done deduplicated=1 failed=0 fetched=8 filtered=0 new=7 notified=7 sources=['tmdb_fixture']

Pipeline result:
  fetched      = 8
  new          = 7
  deduplicated = 1
  filtered     = 0
  notified     = 7
  failed       = 0

Per-source breakdown:
  tmdb_fixture: fetched=8 new=7 dedup=1 filtered=0 notified=7 failed=0
```

字段含义:
- `fetched = 8` — fixture 文件里 8 条
- `new = 7` — 7 条首次入库(其中 2 条 id=603 但字段不同 → 走 signature 合并 → 第 1 条入库,第 2 条命中 dedup)
- `deduplicated = 1` — 1 条已经在 DB 里(本轮 fetch 里的"id 重复"条目)
- `filtered = 0` — 没有被订阅规则挡掉(用了空规则)
- `notified = 7` — 7 条新内容都通过 console 发送成功

**第二次跑会怎样?**

```bash
$ uv run python -m cineradar run-once \
    --source tmdb --notifier console --mock-data \
    --subscriptions config/empty_subscriptions.yaml
```

```
[run-once] sources=['tmdb_fixture'] notifiers=['console'] region=None language='zh-CN' days_back=1 mock=True subs=cli
2026-06-03T01:54:20 [info     ] pipeline.done deduplicated=8 failed=0 fetched=8 filtered=0 new=0 notified=0 sources=['tmdb_fixture']

Pipeline result:
  fetched      = 8
  new          = 0
  deduplicated = 8
  filtered     = 0
  notified     = 0
  failed       = 0
```

`new=0 / notified=0` — 全部命中 dedup,不刷屏。
**这条特性是 CineRadar 能 7×24 后台运行不打扰你的核心保证**。

---

## 跑 `--source all`(所有 fixture 一起)

```bash
$ mavis-trash data/cineradar.db   # 先清空
$ uv run python -m cineradar run-once \
    --source all --notifier console --mock-data \
    --subscriptions config/empty_subscriptions.yaml
```

预期输出:

```
[INFO] --source all 展开为: ['tmdb', 'tvdb', 'anilist', 'trakt', 'rss']
[run-once] sources=['tmdb_fixture', 'tvdb_fixture', 'anilist_fixture', 'trakt_fixture'] notifiers=['console'] ...
[rss_fixture] 无 enabled 跳过(默认 rss.enabled=false)

┌─ 🎬 新片速递 ─────────────────────
│ 标题:黑客帝国 (1999)
... (TMDB 7 张)
┌─ 🎬 新片速递 ─────────────────────
│ 标题:Breaking Bad (2008)
... (TVDB 3 张)
┌─ 🎬 新片速递 ─────────────────────
│ 标题:Dandadan (2024)
... (AniList 3 张)
┌─ 🎬 新片速递 ─────────────────────
│ 标题:Dune: Part Two (2024)
... (Trakt 8 张)

Pipeline result:
  fetched      = 22
  new          = 21
  deduplicated = 1
  filtered     = 17
  notified     = 4
  failed       = 0

Per-source breakdown:
  tmdb_fixture: fetched=8 new=7 dedup=1 filtered=7 notified=0 failed=0
  tvdb_fixture: fetched=3 new=3 dedup=0 filtered=0 notified=3 failed=0
  anilist_fixture: fetched=3 new=3 dedup=0 filtered=2 notified=1 failed=0
  trakt_fixture: fetched=8 new=8 dedup=0 filtered=8 notified=0 failed=0

[INFO] rss.enabled=false 已跳过
```

> 5 个 source 跑下来共 22 条内容(8+3+3+8);`rss` 默认 disabled 跳过(在 `config/default.yaml` 改 `rss.enabled=true` + 填 feeds URL 才启用)。
> 退出码 0 = 全部成功。
> 17 条被默认订阅规则过滤(高分 tv/anime 命中 4 条:TVDB 3 + AniList 1)。

---

## 真实数据源跑通

配置任一真实 source(下面以 TMDB 为例)就能脱离 mock,接上真实 API。

### 申请 TMDB Key(5 分钟)

1. 打开 https://www.themoviedb.org/signup 注册账号。
2. 点头像 → **Settings** → **API** → **"Request an API Key"** →
   选 **Personal / Non-Commercial** → 提交。
3. 拿到的两个值都可用(同时设置时 v4 Bearer 优先):
   - `TMDB_API_KEY` — 32 位 hex(v3 query 参数)
   - `TMDB_BEARER_TOKEN` — `eyJ...` 开头(v4 header,推荐生产环境)

详细图文指引见 [`docs/sources/tmdb.md`](sources/tmdb.md)。

### 写 .env

```bash
$ cp .env.example .env
# 编辑 .env,把 TMDB_API_KEY= 后面填上你申请的 key
```

### 跑一次(真实数据)

```bash
$ uv run python -m cineradar run-once --source tmdb --notifier console
[run-once] sources=['tmdb'] notifiers=['console'] region=None language='zh-CN' days_back=1 mock=False subs=cfg
2026-06-03T01:30:00 [info] tmdb.fetch_done sections=['upcoming', 'now_playing', 'popular', 'trending'] region=None language='zh-CN' total=80 unique=62
2026-06-03T01:30:01 [info] pipeline.done deduplicated=58 failed=0 fetched=62 new=4 notified=4

Pipeline result:
  fetched      = 62
  new          = 4
  deduplicated = 58
  notified     = 4
  failed       = 0
```

> 没设 key 时,CLI 直接给清晰错误:
>
> ```
> [ERROR] 未检测到 TMDB 凭据。请设置 TMDB_API_KEY 环境变量或 v4 token。申请地址:https://www.themoviedb.org/settings/api
> ```
>
> 退出码 2。

### 区域 / 语言 / 回看窗口

```bash
# 看中国大陆今天上映的
uv run python -m cineradar run-once --source tmdb --notifier console --region CN --language zh-CN

# 看日本趋势榜
uv run python -m cineradar run-once --source tmdb --notifier console --region JP --language ja-JP

# TVDB 拉过去 3 天的剧集更新
uv run python -m cineradar run-once --source tvdb --notifier console --days-back 3
```

### 接 Telegram / 飞书 / 邮件

在 `.env` 填好对应变量(详细见 [`docs/notifiers/`](notifiers/) 下各篇),
然后:

```bash
# 1) 先用 test-notify 验证配置(任一渠道,不发新内容,只发测试消息)
uv run python -m cineradar test-notify --notifier telegram
# 成功:[OK] 已通过 telegram 发送测试消息。
# 失败:对应退出码 1/2/3/4 + 错误信息

# 2) 跑一次,把真实数据推到 telegram
uv run python -m cineradar run-once --source tmdb --notifier telegram
```

---

## 下一步

- 理解 pipeline 内部:[`docs/architecture/overview.md`](architecture/overview.md)
- 写自己的订阅规则:[`docs/features/subscriptions.md`](features/subscriptions.md)
- 跨源去重算法:[`docs/architecture/dedup.md`](architecture/dedup.md)
- 部署到服务器:`uv run python -m cineradar run-once` 配 cron / Task Scheduler / systemd,
  见 [`docs/operations/deployment.md`](operations/deployment.md)
