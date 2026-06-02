# 5 分钟跑通 CineRadar

面向第一次接触 CineRadar 的读者,跟着下面 7 步走,5 分钟内把"拉电影 → 写库 → 推 Telegram"完整链路跑通。

> 想立刻看效果,但手头没 TMDB key / Telegram bot?
> 直接跳到 [§ 0. 30 秒零配置演示](#0-30-秒零配置演示mock-模式) — 不用任何 key 也能看完整体验。

---

## 0. 30 秒零配置演示(mock 模式)

如果你只想先看看 CineRadar 长什么样,直接用内置 fixture:

```bash
git clone https://github.com/cineradar/cineradar.git
cd cineradar
uv sync
uv run python -m cineradar run-once --source tmdb --notifier console --mock-data
```

输出:
```
[run-once] source=tmdb_fixture notifiers=['console'] region=None language='zh-CN' mock=True
┌─ 🎬 新片速递 ─────────────────────
│ 标题:黑客帝国 (1999)
│ 元数据:⭐ 7.5/10 | 📅 1999-03-31 | 🆔 TMDB:603
│ 简介:一名年轻的电脑黑客发现,现实世界实际上是由一个名为矩阵的计算机系统控制的。
└────────────────────────────────
... (共 7 条新片卡片)

Pipeline result:
  fetched      = 8
  new          = 7
  deduplicated = 1
  notified     = 7
  failed       = 0
```

**第二次跑会怎样?** 重新执行同一行命令:
```
Pipeline result:
  fetched      = 8
  new          = 0
  deduplicated = 8
  notified     = 0
  failed       = 0
```

去重生效 — 同一个 fixture 跑第二次,什么都不会发。这条特性是 CineRadar 能 7×24
后台运行不刷屏的核心保证。

> `--notifier console` 把卡片打到终端,**不**需要任何 token;它是为 mock 演示而生的。
> 真实部署时把 `console` 换成 `telegram` / `feishu` / `discord` / `email` 即可。

---

## 1. 安装依赖

需要 **Python 3.11+** 和 [uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/cineradar/cineradar.git
cd cineradar
uv sync
```

`uv sync` 会自动建虚拟环境(`.venv/`)并装好所有依赖。验证安装:

```bash
uv run python -m cineradar --version
# 输出: cineradar, version 0.1.0
```

---

## 2. 申请 TMDB API Key

CineRadar 默认从 TMDB([The Movie Database](https://www.themoviedb.org))拉新片信息,
TMDB 是免费、API 友好的电影数据源。

1. 打开 https://www.themoviedb.org/signup 注册账号。
2. 点头像 → **Settings** → 左侧 **API**。
3. 点 **"Request an API Key"** → 选 **Personal / Non-Commercial** → 填应用名(CineRadar 即可)→ 提交。
4. 系统给你两把 key:
   - **API Key (v3 auth)** — 32 位 hex(本教程用这个)
   - **API Read Access Token (v4 auth)** — `eyJ` 开头的 JWT(更稳,生产推荐)

详细图文指引见 [`docs/sources/tmdb.md`](sources/tmdb.md)。

---

## 3. 创建 Telegram Bot(可选,但推荐)

如果你只想用 mock 模式演示,跳过这一步。

1. Telegram 搜索 **@BotFather**(蓝色勾),发送 `/newbot`。
2. 按提示输入 name(显示名)和 username(必须 `bot` 结尾)。
3. BotFather 返回一段长字符串,就是 `bot_token`,形如 `123456789:AAH_bxtZxKJ6fHGkRfYi5l4O4qE_a3Kg9Cjs`。
4. 给自己创建的 bot 发一条任意消息(让 bot 收到第一条消息)。
5. 用浏览器访问,把 `<TOKEN>` 换成你的 token:
   ```
   https://api.telegram.org/bot<TOKEN>/getUpdates
   ```
   在返回 JSON 里找 `"chat":{"id": <正整数>, ...}`,那个正整数就是你的 `chat_id`。

详细图文指引见 [`docs/notifiers/telegram.md`](notifiers/telegram.md)。

![Bot 创建示例](placeholder-botfather.png)

---

## 4. 写 .env

```bash
cp .env.example .env
```

编辑 `.env`,填入刚才拿到的两把 key:

```ini
# TMDB(任选一种,推荐 v4 token)
TMDB_API_KEY=你的32位v3_key
TMDB_BEARER_TOKEN=eyJ开头的v4_token

# Telegram
TELEGRAM_BOT_TOKEN=123456789:AAH_bxtZxKJ6fHGkRfYi5l4O4qE_a3Kg9Cjs
TELEGRAM_CHAT_ID=你的chat_id
```

> `.env` 已被 `.gitignore` 忽略,不会提交到 git。

---

## 5. 初始化数据库

CineRadar 用 SQLite 存内容主表(`content`)和通知历史(`content_notified`)。
第一次运行前先建表:

```bash
uv run python -m cineradar init-db
# 输出: OK: 数据库表已创建
```

> 这会在 `data/cineradar.db` 创建一个 SQLite 文件;不想要时直接 `rm data/cineradar.db` 即可重置。

---

## 6. 跑一次

```bash
uv run python -m cineradar run-once --source tmdb --notifier telegram
```

正常输出:
```
[run-once] source=tmdb notifiers=['telegram'] region=None language='zh-CN' mock=False
2026-06-02T23:30:00 [info] tmdb.fetch_done  sections=['upcoming', 'now_playing', 'popular', 'trending'] region=None language='zh-CN' total=80 unique=62
2026-06-02T23:30:01 [info] pipeline.done    deduplicated=58 failed=0 fetched=62 new=4 notified=4

Pipeline result:
  fetched      = 62
  new          = 4
  deduplicated = 58
  notified     = 4
  failed       = 0
```

打开 Telegram,你应该看到 4 张新片卡片 🎉

`new=4` 表示这次拉到 4 部 TMDB 之前没记录过的新片;`deduplicated=58` 表示
剩下 58 部在数据库里已经存在,跳过通知。

> 立刻再跑一次,你会看到 `new=0, notified=0` — 去重生效。

### 6.1 区域与语言

```bash
# 看中国大陆今天上映的
uv run python -m cineradar run-once --source tmdb --notifier telegram --region CN --language zh-CN

# 看日本趋势榜
uv run python -m cineradar run-once --source tmdb --notifier telegram --region JP --language ja-JP
```

### 6.2 退出码

| 退出码 | 含义 |
| --- | --- |
| 0 | 全部成功 |
| 1 | 有 source / notifier / upsert 失败(详见 stderr 和日志) |
| 2 | 配置缺失(没设 key、未知 source/notifier 名称等) |

---

## 7. 进阶:后台定时跑

CineRadar 的核心能力是**周期性**跑(每 6 小时 / 每天 8 点,等等)。
`serve` 命令还没实现,目前**手动**用 `cron` / `Task Scheduler` / `systemd` 即可:

```bash
# 每 6 小时跑一次,把结果输出到日志
0 */6 * * * cd /path/to/cineradar && uv run python -m cineradar run-once --source tmdb --notifier telegram >> data/run.log 2>&1
```

或者用 `while true; do sleep 21600; ...; done` 这种简单循环也行(不推荐生产)。

`serve` 命令 + APScheduler 集成在 [路线图 v0.6](../../README.md#路线图)。

---

## 常见问题

### Q: `Missing TMDB credentials`,我去哪申请?

参见 [§ 2](#2-申请-tmdb-api-key)。申请地址:https://www.themoviedb.org/settings/api

### Q: `Telegram bot_token 未配置`,我设了呀?

1. 确认 `.env` 在项目根目录(和 `pyproject.toml` 同级)。
2. 确认变量名是 `TELEGRAM_BOT_TOKEN`(全大写,无空格)。
3. 重启 shell / IDE,有些终端不会自动重读 `.env`。
4. `chat_id` 是**数字**(个人)或**负数**(群组,以 `-100` 开头)。频道用 `@channel_name` 也行。

### Q: 怎么添加更多数据源(剧集 / 动漫)?

修改 `config/default.yaml`,把 `enabled: false` 改成 `true`,并填 key。详细参数见各 source 的文档:
- [TMDB](sources/tmdb.md) ✅ 已实现
- TVDB / AniList / Trakt / RSS 计划中,见 [路线图](../../README.md#路线图)

### Q: 怎么加自定义通知渠道(企业微信 / Slack)?

写一个继承 `NotifierBase` 的类,用 `@register_notifier` 装饰器,在
`src/cineradar/notifiers/` 目录下加模块,然后在 `notifiers/__init__.py` 引入即可。
完整示例见 `src/cineradar/notifiers/console.py`(54 行,最简实现)。

### Q: 我看代码里有 `signature` / `merge` / `deduplicator`,是什么意思?

CineRadar 从多个数据源抓同一部电影,可能字段不一样(简介长短、评分高低、海报尺寸)。
**去重合并引擎** (`src/cineradar/dedup.py`) 按 `signature`(blake2b 哈希)
把"同一部电影"的所有记录合成一条,字段按优先级取最优。
设计细节见 [`docs/architecture/dedup.md`](architecture/dedup.md)。

### Q: 我要部署到服务器,需要改什么?

1. 把 `LOG_FORMAT` 改成 `json`(便于集中采集)。
2. 改用 PostgreSQL:`DATABASE_URL=postgresql+asyncpg://user:pass@host/db`。
3. 用 `systemd` / `supervisord` 跑 `serve` 命令(等实现后)。
4. .env 用 secret manager 注入,**不要** commit。

---

## 接下来的阅读

- 架构总览:[README.md](../../README.md)
- 去重合并引擎设计:[docs/architecture/dedup.md](architecture/dedup.md)
- TMDB 数据源适配器:[docs/sources/tmdb.md](sources/tmdb.md)
- Telegram 通知渠道:[docs/notifiers/telegram.md](notifiers/telegram.md)
