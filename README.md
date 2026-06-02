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
    end

    subgraph Pipeline["Pipeline"]
        Fetch[fetch 拉取]
        Dedup[Deduplicator 去重合并]
        Filter[订阅规则过滤]
    end

    DB[(SQLite<br/>content + content_notified)]
    Scheduler[APScheduler<br/>定时调度]

    Sources --> Fetch
    Fetch --> Dedup
    Dedup --> DB
    DB --> Filter
    Filter -->|新内容| Notifiers

    subgraph Notifiers["通知渠道"]
        TG[Telegram]
        FS[飞书 Webhook]
        Email[邮件 SMTP]
        DC[Discord]
    end

    Scheduler -.cron. -> Sources
    Notifiers --> User([用户])
```

## 核心能力

| 能力        | 说明                                    | 状态 |
| ----------- | --------------------------------------- | ---- |
| 多源采集    | TMDB / TVDB / AniList / Trakt / RSS     | 进行中 |
| 去重与合并  | 同一作品跨源合并,标题归一化             | 进行中 |
| 订阅规则    | 按地区、类型、演员、导演订阅             | 待办  |
| 实时通知    | Telegram / 飞书 / 邮件 / Discord Webhook | 进行中 |
| Web 控制台  | 浏览历史、订阅管理、收藏                 | 待办  |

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
│   ├── cli.py              # CLI 入口(click)
│   ├── config.py           # 配置加载
│   ├── db.py               # 数据库引擎
│   ├── db_models.py        # Content + ContentNotified
│   ├── exceptions.py       # 异常体系
│   ├── logger.py           # structlog 配置
│   ├── scheduler.py        # APScheduler 封装
│   ├── sources/            # 数据源适配器
│   │   ├── base.py
│   │   └── tmdb.py ...
│   └── notifiers/          # 通知渠道
│       ├── base.py
│       └── telegram.py ...
├── tests/                  # 测试
│   ├── conftest.py
│   └── test_smoke.py
├── config/                 # 配置
│   └── default.yaml
├── data/                   # 运行数据(SQLite db)
├── docs/                   # 文档
├── .env.example
├── pyproject.toml
└── README.md
```

## 路线图

- [x] v0.1 — 项目骨架 + 基础数据源 + 通知
- [ ] v0.2 — 接入 TVDB / AniList,加剧集和动漫
- [ ] v0.3 — Trakt 综合源 + RSS 兜底
- [ ] v0.4 — 订阅规则 & 关键词过滤
- [ ] v0.5 — 端到端集成 + 5 分钟 quickstart
- [ ] v1.0 — 多源去重 + Web 控制台

---

起手不易,先跑通最小链路,再叠功能。
