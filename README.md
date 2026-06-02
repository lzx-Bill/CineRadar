# CineRadar

> 全球新片雷达 — 7×24 监听全网新电影、新剧集、新动漫,一有动静立刻通知你。

## 项目目标

追踪并聚合全球范围内的新发布视频内容,覆盖:

- 🎬 电影(院线、流媒体首映)
- 📺 电视剧 / 剧集
- 🎌 动画 / 动漫(日番、国创、欧美动画)
- 🎞️ 纪录片 / 综艺(可选)

## 架构

```mermaid
flowchart LR
    subgraph Sources["数据源 (Sources)"]
        TMDB[TMDB 电影]
        TVDB[TVDB 剧集]
        AniList[AniList 动漫]
        Trakt[Trakt 综合]
        RSS[RSS 兜底]
        Fixture[Fixture 演示]
    end

    subgraph Pipeline["Pipeline (ContentPipeline)"]
        Fetch[source.fetch 拉取]
        Dedup[Deduplicator.upsert<br/>签名去重 + 字段合并]
        Filter[24h 通知去重<br/>同 content+notifier 跳过]
    end

    DB[(SQLite<br/>content + content_notified)]
    Scheduler[APScheduler<br/>定时调度]

    Sources --> Fetch
    Fetch --> Dedup
    Dedup -->|is_new| DB
    DB --> Filter
    Filter -->|未通知过| Notifiers
    Notifiers -->|记录成功/失败| DB

    subgraph Notifiers["通知渠道"]
        TG[Telegram]
        FS[飞书 Webhook]
        Email[邮件 SMTP]
        DC[Discord]
        Console[Console stdout<br/>mock 演示]
    end

    Scheduler -.cron. -> Sources
    Notifiers --> User([用户])
```

**数据流**(单次 `run-once`):

1. `source.fetch()` — 拉原始内容(TMDB / TVDB / fixture)
2. `Deduplicator.upsert()` — 写 `content` 表;返回 `(content, is_new)`
3. 24h 窗口检查 — 在 `content_notified` 表查"最近是否通知过"
4. 对未通知过的内容调用 `notifier.send()`,结果写回 `content_notified`
5. 汇总 `RunResult(fetched, new, deduplicated, notified, failed)` 返回

异常隔离:source / notifier 任何子步骤失败都只影响当条,流水线不崩。

## 核心能力

| 能力        | 说明                                    | 状态 |
| ----------- | --------------------------------------- | ---- |
| 多源采集    | TMDB / TVDB / AniList / Trakt / RSS     | 进行中 |
| 去重与合并  | 同一作品跨源合并,标题归一化             | ✅ MVP |
| 端到端 Pipeline | 拉取 → 去重 → 通知 → 持久化,一气呵成 | ✅ MVP |
| 订阅规则    | 按地区、类型、演员、导演订阅             | 待办  |
| 实时通知    | Telegram / 飞书 / 邮件 / Discord Webhook | ✅ MVP |
| Web 控制台  | 浏览历史、订阅管理、收藏                 | 待办  |

> 5 分钟跑通见 [`docs/quickstart.md`](docs/quickstart.md)。

## 数据源

- **TMDB** — 主流电影/剧集,API 友好,免费额度够用
- **TVDB** — 剧集数据最全
- **AniList** — 动漫
- **Trakt** — 社区驱动,日历功能强大
- **RSS** — 兜底各官方频道

## 通知渠道

- [x] Telegram Bot
- [x] 飞书 Webhook
- [x] 邮件(SMTP)
- [x] Discord Webhook

## 目录结构

```
CineRadar/
├── src/cineradar/          # 核心代码
│   ├── cli.py              # CLI 入口(click) — run-once 走 ContentPipeline
│   ├── config.py           # 配置加载
│   ├── db.py               # 数据库引擎
│   ├── db_models.py        # Content + ContentNotified
│   ├── dedup.py            # 跨源去重合并引擎
│   ├── exceptions.py       # 异常体系
│   ├── logger.py           # structlog 配置
│   ├── pipeline.py         # ContentPipeline(fetch → dedup → notify)
│   ├── scheduler.py        # APScheduler 封装
│   ├── sources/            # 数据源适配器
│   │   ├── base.py
│   │   ├── tmdb.py
│   │   └── fixtures/
│   │       └── tmdb_movies.json   # mock 演示数据
│   └── notifiers/          # 通知渠道
│       ├── base.py
│       ├── console.py      # stdout notifier(mock 用)
│       └── telegram.py
├── tests/                  # 测试
│   ├── conftest.py
│   ├── test_smoke.py
│   ├── test_dedup.py
│   ├── test_source_tmdb.py
│   ├── test_notifier_telegram.py
│   └── test_integration_mvp.py
├── config/                 # 配置
│   └── default.yaml
├── data/                   # 运行数据(SQLite db)
├── docs/                   # 文档
│   ├── quickstart.md       # 5 分钟跑通指南
│   ├── architecture/       # 架构设计
│   ├── sources/            # 数据源适配器文档
│   └── notifiers/          # 通知渠道文档
├── .env.example
├── pyproject.toml
└── README.md
```

## 路线图

- [x] v0.1 — 项目骨架 + 基础数据源 + 通知
- [ ] v0.2 — 接入 TVDB / AniList,加剧集和动漫
- [ ] v0.3 — Trakt 综合源 + RSS 兜底
- [ ] v0.4 — 订阅规则 & 关键词过滤
- [x] v0.5 — 端到端集成 + 5 分钟 quickstart(ContentPipeline + mock-data 演示)
- [ ] v1.0 — 多源去重 + Web 控制台

---

起手不易,先跑通最小链路,再叠功能。
