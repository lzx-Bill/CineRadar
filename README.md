# CineRadar

[![CI](https://github.com/<your-org>/<your-repo>/actions/workflows/ci.yml/badge.svg)](https://github.com/<your-org>/<your-repo>/actions/workflows/ci.yml)

> 全球新片雷达 — 7×24 监听全网新电影、新剧集、新动漫,一有动静立刻通知你。

追踪并聚合全球范围内的新发布视频内容,覆盖电影、剧集、动漫三种类型;
通过多源采集 + 跨源去重 + 关键词过滤,把"你关心的新片"精准推送到
Telegram / 飞书 / 邮件等渠道。

- **当前状态**:v0.3.0(v0.3 实施完成),5 个真实数据源(TMDB / TVDB / AniList / **Trakt** / **RSS**)
  + 5 个 fixture mock 源 + 4 个通知渠道(Console / Telegram / 飞书 / 邮件)
  + 订阅规则 + 跨源去重 + 端到端 `ContentPipeline` + **`serve` 长驻进程命令** +
  **Alembic 迁移框架** + **pre-commit/CI 双锁质量门** + **真 e2e skip-mode 框架**。
- **质量门**:`pytest 603/603 pass`(默认 -m "not real",11 个真 e2e 用例 deselected),`ruff check . 0 errors`,`mypy --strict src/cineradar 0 errors (27 source files)`,`pre-commit run --all-files` 全 PASS。
- **代码量**: `src/cineradar/` 约 7800 行(27 个 .py 文件 = 25 + serve.py + migrations.py),`tests/` 约 8500 行(603 个测试用例,14 个 .py 文件 = 12 + test_e2e_real.py + test_serve.py)。
- **依赖**:Python 3.11+ / httpx / SQLAlchemy 2 async / APScheduler / structlog /
  tenacity / aiosmtplib / feedparser / alembic。**无需**任何外部数据库,默认 SQLite。

---

## 5 分钟跑通

```bash
git clone <repo-url>
cd cineradar
uv sync
uv run python -m cineradar init-db              # 智能 init(等价 `alembic upgrade head`)
uv run python -m cineradar list-sources          # 看到 10 个 source(5 真实 + 5 fixture)
uv run python -m cineradar list-notifiers        # 看到 4 个 notifier
uv run python -m cineradar run-once --source tmdb --notifier console --mock-data
```

每步的实际输出见 [`docs/quickstart.md`](docs/quickstart.md)。整条命令链
跑通不到 1 分钟,不需要任何 API key。

> 数据库迁移细节见 [`docs/operations/migrations.md`](docs/operations/migrations.md)。
> `init-db` 是智能路径(已有 `alembic_version` → upgrade head,否则
> `create_all` + `alembic stamp head`)。

---

## 核心架构

```mermaid
flowchart LR
    subgraph Sources[数据源]
        TMDB[TMDB 电影]
        TVDB[TVDB 剧集]
        AniList[AniList 动漫]
        Trakt[Trakt 电影<br/>OAuth2]
        RSS[RSS 兜底<br/>feedparser]
    end

    subgraph Pipeline[ContentPipeline]
        Fetch[source.fetch]
        Dedup[Deduplicator.upsert<br/>跨源 ID + signature 合并]
        Subs[SubscriptionEngine.filter<br/>关键词 / 类型 / 地区 / 评分]
        Notify[通知去重<br/>24h 窗口]
    end

    DB[(SQLite<br/>content + content_notified)]
    Sub[config/subscriptions.yaml]

    Sources --> Fetch
    Fetch --> Dedup
    Dedup -->|is_new| DB
    DB -->|new content| Subs
    Sub -.加载.-> Subs
    Subs -->|通过| Notify
    DB --> Notify
    Notify --> Notifiers[通知渠道]
    Notifiers -->|success/failed| DB

    subgraph Notifiers[通知渠道]
        TG[Telegram Bot]
        FS[飞书 Webhook]
        Mail[SMTP 邮件]
        Out[Console stdout]
    end

    Notifiers --> User([用户])
```

**单次 `run-once` 的数据流**(`src/cineradar/pipeline.py`):

1. 对每个 source 调 `source.fetch()` 拉原始内容(TMDB / TVDB / AniList / Trakt / RSS / fixture)
2. 对每条 `Content` 调 `Deduplicator.upsert()` 写 `content` 表;`is_new=True` 的进入下一步
3. (可选) 用 `SubscriptionEngine` 按订阅规则过滤新内容 — 命中至少一条规则才进通知环节
4. 过滤掉"最近 24h 内已通过同渠道成功通知过"的内容
5. 对剩下的新内容调每个 notifier 的 `send()`,结果写回 `content_notified`
6. 汇总为 `RunResult(fetched, new, deduplicated, filtered, notified, failed)` 返回

**异常隔离**:source / notifier / upsert 任何子步骤失败都只影响当条记录,
流水线本身不中断(`_run_single_source` 内部对每个环节都 try/except)。

---

## 数据源(已实现)

| 名称 | 类型 | API | 认证 | 状态 |
| --- | --- | --- | --- | --- |
| [TMDB](docs/sources/tmdb.md) | 电影 | REST v3 | v3 API Key / v4 Bearer | ✅ 完整 |
| [TVDB](docs/sources/tvdb.md) | 剧集 | REST v4 | API Key + Patron PIN(JWT) | ✅ 完整 |
| [AniList](docs/sources/anilist.md) | 动漫 | GraphQL | token 可选(匿名 30/min,带 token 90/min) | ✅ 完整 |
| [Trakt](docs/sources/trakt.md) | 电影 | REST v2 | OAuth2 client credentials(`TRAKT_CLIENT_ID` + `TRAKT_CLIENT_SECRET`) | ✅ 完整 |
| [RSS](docs/sources/rss.md) | 任意 | RSS / Atom | 无(公开协议) | ✅ 完整 |
| `*_fixture` | — | 本地 JSON | 无 | ✅ mock 演示用 |

每个 source 都有对应的 `*_fixture` mock 版本(读 `src/cineradar/fixtures/*.json`),
通过 `--mock-data` 标志自动启用,无需任何 API key 即可演示完整 pipeline。

## 通知渠道(已实现)

| 名称 | 协议 | 关键能力 | 状态 |
| --- | --- | --- | --- |
| [Console](docs/notifiers/console.md) | stdout | mock 演示、调试,UTF-8 reconfigure | ✅ |
| [Telegram](docs/notifiers/telegram.md) | Bot API | MarkdownV2、25 msg/s 限流、3 chat | ✅ |
| [飞书](docs/notifiers/feishu.md) | Webhook | 交互式卡片、签名校验、5 req/s | ✅ |
| [Email](docs/notifiers/email.md) | SMTP | HTML + 纯文本、STARTTLS/SSL 自适应、SMTPResponseException 不重试 | ✅ |

每个 notifier 都实现了 `test_send()`,可用 `python -m cineradar test-notify --notifier <name>`
发送一条测试消息,验证配置是否正确。

---

## 安装与运行

**前置**:Python 3.11+ 和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync
```

启动顺序(详细见 [quickstart](docs/quickstart.md)):

| 步骤 | 命令 | 作用 |
| --- | --- | --- |
| 1 | `uv run python -m cineradar --version` | 验证安装(应输出 `cineradar, version 0.3.0`) |
| 2 | `uv run python -m cineradar init-db` | **智能 init** — 已有 `alembic_version` → `upgrade head`,否则 `create_all` + `stamp head`(兜底兼容 v0.2.0 旧 DB) |
| 3 | `uv run python -m cineradar list-sources` | 列出已注册 source(10 个,5 真 + 5 fixture) |
| 4 | `uv run python -m cineradar list-notifiers` | 列出已注册 notifier(4 个) |
| 5 | `uv run python -m cineradar run-once --source tmdb --notifier console --mock-data` | 跑一次 pipeline(mock 数据) |
| 6(可选) | `uv run python -m cineradar serve --force --schedule '*/15 * * * *'` | 启动常驻进程(15 分钟一跑,APScheduler + 跨平台信号优雅退出) |

`run-once` 命令支持的开关:

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `--source` / `--source NAME ...` / `--source all` | (必填) | 数据源,`all` = `config.sources` 里所有 `enabled=true` 的源 |
| `--notifier` | (可选,可不传=只入库不通知) | 通知渠道,可多次 |
| `--region` | (None) | TMDB ISO 3166-1 国家码,影响 upcoming/now_playing |
| `--language` | `zh-CN` | TMDB 返回字段语言 |
| `--days-back` | 1 | TVDB 拉过去 N 天的更新 |
| `--mock-data` | (False) | 用 `*_fixture` 替代真实 API |
| `--subscriptions` | (config 路径) | 覆盖 `config.subscriptions.config_path` |

退出码:

| 退出码 | 含义 |
| --- | --- |
| 0 | 全部成功 |
| 1 | 有 source / notifier / upsert 失败(详见 stderr + 日志) |
| 2 | 配置缺失或未知 source / notifier 名 |

---

## 配置

| 位置 | 作用 | 优先级 |
| --- | --- | --- |
| `config/default.yaml` | 默认结构(数据源开关、调度 cron、数据库 URL 等) | 最低 |
| `config/local.yaml` | 团队/个人覆盖(可选) | 中 |
| `.env` | 密钥(TMDB_API_KEY、TELEGRAM_BOT_TOKEN 等) | 最高 |

订阅规则写在 `config/subscriptions.yaml`,可被 `--subscriptions` 覆盖。
完整字段说明见 [`docs/features/subscriptions.md`](docs/features/subscriptions.md)。

`config/default.yaml` 的 `sources` / `notifiers` 段只用来控制 `--source all` 的展开;
`run-once --source <name>` 不读这个开关,直接构造 source。

---

## 仓库结构

```
CineRadar/
├── src/cineradar/                  # 核心代码(27 个 .py 文件,~7800 行)
│   ├── cli.py                      # click 入口(run-once / list-* / test-notify / **serve**)
│   ├── config.py                   # .env + YAML 加载
│   ├── db.py / db_models.py        # SQLAlchemy async + Content / ContentNotified
│   ├── migrations.py               # **Alembic smart init**(upgrade head / create_all+stamp 兜底)
│   ├── dedup.py                    # 跨源去重合并引擎(normalize / signature / merge)
│   ├── pipeline.py                 # ContentPipeline + FixtureSource
│   ├── scheduler.py                # APScheduler 封装
│   ├── serve.py                    # **ServerRunner**(asyncio + AsyncIOScheduler + 跨平台信号优雅退出)
│   ├── subscriptions.py            # SubscriptionRule + SubscriptionEngine
│   ├── exceptions.py               # 异常体系
│   ├── logger.py                   # structlog 配置
│   ├── sources/                    # 数据源适配器
│   │   ├── tmdb.py / tvdb.py / anilist.py / trakt.py / rss.py
│   │   └── fixtures/               # mock JSON(tmdb_movies / tvdb_shows / anilist_anime / trakt_movies / rss_feeds)
│   └── notifiers/                  # 通知渠道
│       ├── console.py / telegram.py / feishu.py / email.py
├── alembic/                        # **Alembic 迁移目录**(env.py async + versions/)
├── tests/                          # 603 用例(14 个 .py 文件)
│   ├── test_smoke.py               # 8 用例(import / CLI / fixture 存在性)
│   ├── test_dedup.py               # 67 用例(normalize / signature / merge / repo)
│   ├── test_source_*.py            # 5 个 source(tmdb 25 / tvdb 46 / anilist 50 / **trakt 34** / **rss 28**)
│   ├── test_notifier_*.py          # 4 个 notifier(telegram 36 / feishu 51 / email 88)
│   ├── test_subscriptions.py       # 63 用例
│   ├── test_integration_mvp.py     # 端到端 Phase 1
│   ├── test_integration_v2.py      # 端到端 Phase 2(含 Trakt / RSS 集成)
│   ├── test_serve.py               # **6 用例(serve 启动 / 调度 / 信号 / 异常隔离 / config disabled / force 覆盖)**
│   └── test_e2e_real.py            # **5 用例(真 e2e skip-mode,无凭据自动 skip)**
├── config/                         # 配置
│   ├── default.yaml
│   ├── subscriptions.yaml
│   └── empty_subscriptions.yaml    # 空规则文件,用于"先看效果"的演示
├── data/                           # 运行时 SQLite db(被 .gitignore)
├── docs/                           # 本目录
├── .env.example
├── .pre-commit-config.yaml         # **pre-commit hooks(ruff check --fix + ruff format + mypy strict)**
├── .github/workflows/ci.yml        # **CI(ubuntu-latest:pytest / ruff / mypy / pre-commit / alembic roundtrip)**
├── pyproject.toml
└── README.md
```

---

## 阅读路径

| 你是… | 推荐顺序 |
| --- | --- |
| 第一次接触 | [quickstart](docs/quickstart.md) → [architecture](docs/architecture/overview.md) → [sources/tmdb](docs/sources/tmdb.md) |
| 想接真实 API | [sources/](docs/sources/) 下三篇 → [.env.example](.env.example) |
| 想接企业内部 IM | [notifiers/](docs/notifiers/) 下四篇 → 自己照着 `console.py` 写一个 |
| 想部署到服务器 | [operations/deployment](docs/operations/deployment.md) → [CHANGELOG](CHANGELOG.md) |

---

## 路线图 & 后续

- 详细 v0.3 候选 feature 清单: [`docs/v0.3-backlog.md`](docs/v0.3-backlog.md)(11 条 P0/P1/P2)
- v0.8 / v1.0 Web 控制台 sketch: [`docs/v0.8-web-console.md`](docs/v0.8-web-console.md)
- 详细 v0.2.0 release 详情: [`CHANGELOG.md`](CHANGELOG.md)



- [x] v0.1 — 项目骨架 + 基础设施(structlog / config / db)
- [x] v0.2 — TMDB 电影源 + Telegram notifier
- [x] v0.3 — 跨源去重合并引擎(signature + 字段优先级)
- [x] v0.4 — ContentPipeline + APScheduler 封装
- [x] v0.5 — TVDB / AniList 真实源 + 飞书 / 邮件 / Console notifier
- [x] v0.6 — 订阅规则(关键词 / 类型 / 地区 / 评分 / 年份)+ Trakt 占位
- [x] v0.7 — Trakt 真实实现(OAuth2 client credentials)+ RSS 兜底源(feedparser)
- [x] v0.7.1 — **Alembic 数据库迁移**(init schema + env.py async + CI roundtrip + 文档);`create_all` 在 `init-db` 命令里仍作为兜底保留
- [x] v0.3.0 — **质量门基建 + 真 e2e 框架 + `serve` 长驻进程命令**:`.pre-commit-config.yaml` + `.github/workflows/ci.yml`(pytest / ruff / mypy / pre-commit / alembic roundtrip)、`tests/test_e2e_real.py`(5 用例 skip-mode)+ `tests/test_serve.py`(6 用例含异常隔离)+ `serve.py`(APScheduler + 跨平台信号优雅退出)+ `cli.serve_cmd`(`--schedule` / `--source` / `--notifier` / `--force`)+ `docs/operations/deployment.md` 加 systemd unit + Windows Task Scheduler 模板
- [ ] v0.8 — **Web 控制台后端 API**(REST + 鉴权 + OpenAPI);`pre-commit + 真 e2e 框架 + alembic + serve` 已在 v0.3 完成,v0.8 的重头戏是 Web 后端 + 前后端打通([sketch](docs/v0.8-web-console.md))
- [ ] v1.0 — Web 控制台前端 UI(浏览历史 / 订阅管理 / 收藏)

---

## 许可证

MIT。
