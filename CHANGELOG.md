# Changelog

CineRadar 项目的所有重要变更记录。
格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

---

## [0.2.0] — 2026-06-03 — Phase 3 v0.7 完成(Trakt 真实源 + RSS 兜底源 + lint 全清)

> 本次发布:Trakt 真实 OAuth2 实现 + RSS 兜底源 + ruff 0 + mypy 0 + 532/532 测试全绿。
> e2e 实测见本仓库 `.mavis/plans/outputs/phase3-v07-e2e/deliverable.md`。

### Added

| Commit | 模块 | 摘要 |
| --- | --- | --- |
| `e0cf015` | source | **Trakt 真实源**(`src/cineradar/sources/trakt.py`,754 行):OAuth2 client credentials 流程,trending / popular / anticipated 端点,4 req/s 限速,3 次重试(5xx / 超时 / 429 守 Retry-After),内存 + 磁盘双层 token 缓存(`data/trakt_token.json`),完整 34 用例测试。**RSS 兜底源**(`src/cineradar/sources/rss.py`,393 行):feedparser 解析,每 feed 1 req/s 限速,单 feed / 单 entry 失败隔离,28 用例测试。 |
| `e0cf015` | fixture | `src/cineradar/fixtures/trakt_movies.json`(8 条 mock 电影:Dune / Oppenheimer / Poor Things / Spider-Verse / etc.)+ `rss_feeds.json`(2 个 mock feed,5 条 entry) |
| `e0cf015` | test | `tests/test_source_trakt.py`(34 用例)+ `tests/test_source_rss.py`(28 用例) |
| `d4079d6` | docs | `docs/sources/trakt.md` 重写(OAuth 流程 + 端点 + 限速 + 错误处理)+ `docs/sources/rss.md` 新增(配置 feeds + signature + 兜底场景说明) |
| `e0cf015` | deps | `pyproject.toml` + `uv.lock`:`feedparser>=6.0` 运行时依赖;`types-PyYAML` dev 依赖 |
| `1dc153f` | lint-fix | ruff 7 错(dedup.py SIM103 / notifiers/console.py SIM105 / sources/tmdb.py N818 / sources/tvdb.py 2× N818 / tests/test_dedup.py F841 / tests/test_notifier_telegram.py N802)清零 |
| `1dc153f` | mypy-fix | mypy 17 错清零:config.py / subscriptions.py `import-untyped`(types-PyYAML 装);logger.py StructlogError 加 type: ignore + cast;tvdb.py / tmdb.py / anilist.py 加 `ClassVar[str]` 给 `name`;tvdb.py cast token;telegram.py cast resp.json;cli.py 删 unused-ignore + cast test_send;pipeline.py 加 ClassVar;anilist.py 收紧 typing |
| `481c68e` | mypy-env | `uv add --dev mypy>=1.8 types-pyyaml>=6.0.12.20260518` 强制装到项目 .venv(原 mypy 落到全局 D:\env\Python311 报 import-untyped 误错);trakt.py 删 1 个 redundant cast(mypy 1.18 新增 `warn_redundant_casts` 检测到) |

### Changed
- `config/default.yaml`:`sources.trakt` 加 `client_id_env` / `client_secret_env`;
  `sources.rss` 已有 feeds 字段(本任务启用)
- `src/cineradar/sources/__init__.py`:import `rss` 模块
- `src/cineradar/pipeline.py`:`MOCK_SOURCE_MAPPING` 加 `trakt` + `rss`
- `src/cineradar/cli.py`:`_build_real_source` 加 trakt / rss 真实构造分支
- `tests/test_integration_v2.py`:`TestTraktPlaceholder` 改契约(无 API key
  → `SourceError`,被 pipeline 隔离,不再"静默跳过")
- `README.md` 路线图 v0.7 划掉打勾,数据源表加 Trakt / RSS 行
- `README.md` 模块清单里 src/cineradar/ 行数 + tests/ 用例数更新
- `pyproject.toml` version `0.1.0` → `0.2.0`
- `src/cineradar/__init__.py` `__version__` `0.1.0` → `0.2.0`
- `config/default.yaml` `app.version` `0.1.0` → `0.2.0`

### Quality Gate(v0.7 硬要求:0 错)

| 指标 | v0.1.0 末 | v0.2.0 末 | 差 |
| --- | --- | --- | --- |
| pytest | 470/470 | **532/532 pass in 84.73s** | +62(Trakt 34 + RSS 28) |
| `ruff check .` | 7 errors | **0 errors** | -7 |
| `mypy src/cineradar` | 18 errors(25 source files) | **0 errors(25 source files)** | -18 |

### Verified run-once 输出(e2e 实测,本环境无 Trakt 真 key,只跑 mock)

| 命令 | fetched | new | deduplicated | filtered | notified | failed | 备注 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `--source all --notifier console --mock-data`(fresh DB) | 22 | 21 | 1 | 17 | 4 | 0 | 订阅命中 4 条(高分 tv/anime) |
| `--source all --notifier console --mock-data`(再跑) | 22 | 0 | 22 | 0 | 0 | 0 | 内容已入库,全部去重 |
| `--source rss --notifier console --mock-data` | 5 | 5 | 0 | 5 | 0 | 0 | RSS 全被订阅规则过滤(tmdb/tv/anime 类型不命中) |
| `--source rss --notifier console --mock-data --subscriptions config/empty_subscriptions.yaml` | 5 | 5 | 0 | 0 | 5 | 0 | 空规则:全过 |

### Known Limitations(v0.2.0 末状态)

- **Trakt 还需要真 OAuth 才能跑非 mock**:本环境无 `TRAKT_CLIENT_ID` / `TRAKT_CLIENT_SECRET`,
  e2e 仅跑了 mock(8 条 fixture 电影)。生产使用前需到 https://trakt.tv/oauth/applications
  申请 application,把 client_id / secret 填进 `.env`。
- **RSS 兜底源默认 `enabled: false` + `feeds: []`**:用户需在 `config/default.yaml`
  改 `enabled: true` 并填入真实 feed URL(例:https://example.com/rss.xml)。
  留空时 `--source all` 不会展开 rss(本环境 e2e 因此只跑了 4 个源)。
- **serve 命令尚未实装**:`ContentPipeline` 完整可跑,APScheduler 封装完成,
  但 `serve` 子命令只是占位(打"未实现"就退)。生产用 cron / systemd +
  `run-once` 组合即可。
- **没有 Alembic 迁移**:schema 变更依赖 `Base.metadata.create_all` 兜底,
  新表/新列需要手动 SQL。
- **fuzzy 兜底未实现**:跨源 ID + signature 都不命中时,直接视为"新内容";
  1k 量级不必要,后续可加 trigram 相似度。

---

## [Unreleased] — Phase 2.1 文档收尾

### Added
- `README.md` 重写:5 分钟跑通、架构图、命令表、目录结构
- `docs/quickstart.md` 5 步重写(uv sync → init-db → list-sources → list-notifiers → run-once --mock-data)
- `docs/architecture/overview.md` 架构总览(mermaid 流程图 + 时序图)
- `docs/sources/trakt.md` 新增(占位 + 未来实装计划)
- `docs/notifiers/console.md` 新增(stdout 卡片)
- `docs/features/subscriptions.md` 完整重写(YAML schema + 匹配规则 + 调试)
- `docs/features/dedup.md` 从 `architecture/` 移过来并重写
- `docs/operations/deployment.md` 新增(systemd / Task Scheduler / 容器 / cron)
- `docs/notifiers/email.md` 加 `### 6.1 SMTPResponseException 不重试` 专门小节
- `CHANGELOG.md` 本文件

### Changed
- `docs/architecture/dedup.md` 删除(已搬到 `docs/features/dedup.md`)
- `docs/notifiers/email.md` 速率与重试章节细化

---

## [0.1.0] — 2026-06-03 — Phase 2 完成

> 多源采集 + 跨源去重 + 订阅规则 + 4 个通知渠道的端到端 MVP。
> 全量测试 **468/468 pass**;ruff 7 + mypy 18 已知错,在 v0.2.0 收尾
> (见本节 `Known Limitations`)。

### 阶段总览

- **数据源**:3 个真实(TMDB / TVDB / AniList)+ 1 个占位(Trakt)+ 3 个 fixture
- **通知渠道**:Console / Telegram / 飞书 / Email
- **核心模块**:ContentPipeline + Deduplicator + SubscriptionEngine
- **测试**:468 用例(单元 + 集成 + 端到端)

### Added(本阶段所有 commit)

| Commit | 模块 | 摘要 |
| --- | --- | --- |
| `946ab92` | infra | 项目骨架 + structlog / config / SQLAlchemy async 引擎 / APScheduler 封装 / 异常体系 |
| `bb55f4e` | notifier | Telegram Bot 通知(MarkdownV2 + 多 chat + 25 msg/s 限流) |
| `a97d8d6` | dedup | 跨源去重合并引擎(normalize_title + signature + 字段优先级 + partial unique index) |
| `eb54c97` | source | TMDB 电影源(v3 API key + v4 Bearer + 4 端点 + 4 req/s 限速 + 3 次重试) |
| `8257107` | pipeline | ContentPipeline MVP(fetch → dedup → notify) + 集成测试 |
| `a011bb1` | notifier | 飞书 Webhook 通知(交互式卡片 + 签名校验 + 5 req/s 限流) |
| `568bd35` | source | TVDB 剧集源(Patron 订阅 + JWT 缓存 + 24h 更新窗口 + Retry-After) |
| `bbf0b2b` | source | AniList 动漫源(GraphQL + token 可选 + per_page 1-50 限速) |
| `2d16cf9` | feature | 订阅规则(关键词 / 类型 / 地区 / 评分 / 年份 / 通知渠道限定) |
| `6773ea7` | notifier | SMTP 邮件通知(aiosmtplib + HTML + 纯文本 + STARTTLS/SSL 自适应) |
| `15cf89c` | fix | Email 修复:`SMTPResponseException` 不重试(只重试 transient) |
| `61fbcbe` | integration | Phase 2 整合:多源 / `--source all` / `--mock-data` / `--subscriptions` 覆盖 / 22 个新端到端测试 |

### 模块清单

| 模块 | 行数 | 关键 API |
| --- | --- | --- |
| `cli.py` | ~510 | `main` / `list-sources` / `list-notifiers` / `init-db` / `run-once` / `test-notify` / `serve`(占位) |
| `config.py` | 151 | `load_config()` / `CineRadarConfig` / `_find_config_dir()` |
| `db.py` | 110 | `init_engine` / `get_session_factory` / `create_all` / `dispose_engine` |
| `db_models.py` | 135 | `Content` / `ContentNotified` / partial unique index |
| `dedup.py` | 655 | `normalize_title` / `extract_year` / `compute_signature` / `merge_contents` / `Deduplicator` |
| `subscriptions.py` | 563 | `SubscriptionRule` / `SubscriptionEngine` / `load_rules` / `save_rules` |
| `pipeline.py` | 679 | `ContentPipeline` / `RunResult` / `FixtureSource` / `TVDBFixtureSource` / `AniListFixtureSource` |
| `scheduler.py` | 86 | `CineRadarScheduler` / `add_cron` / `add_interval` |
| `sources/tmdb.py` | 477 | `TMDBClient` / `TMDBMovieSource` |
| `sources/tvdb.py` | 765 | `TVDBClient` / `TVDBShowSource` |
| `sources/anilist.py` | 767 | `AniListClient` / `AniListAnimeSource` |
| `sources/trakt.py` | 70 | `TraktSource`(占位) |
| `notifiers/console.py` | 99 | `ConsoleNotifier` |
| `notifiers/telegram.py` | 448 | `TelegramNotifier` |
| `notifiers/feishu.py` | 618 | `FeishuNotifier` |
| `notifiers/email.py` | 680 | `EmailNotifier` |
| `exceptions.py` | 45 | `CineRadarError` / `SourceError` / `NotifierError` / `PipelineError` / `DatabaseError` / `ConfigError` |
| `logger.py` | 80 | `configure_logging` / `get_logger` |

合计 `src/cineradar/`: ~7300 行(含 fixture JSON,纯代码约 6800 行)。

### 测试清单(468 用例)

| 文件 | 用例 | 范围 |
| --- | --- | --- |
| `test_smoke.py` | 8 | 基础 import / 命令行 / fixture 存在性 |
| `test_dedup.py` | 67 | normalize / extract / signature / merge / repository / upsert |
| `test_source_tmdb.py` | 25 | TMDB 客户端 + 适配器(respx 拦截 httpx) |
| `test_source_tvdb.py` | 46 | TVDB 客户端(JWT 缓存 / 限速 / 重试)+ 适配器 |
| `test_source_anilist.py` | 50 | AniList 客户端(GraphQL 限速)+ 适配器(trending/upcoming/airing) |
| `test_notifier_telegram.py` | 36 | Telegram(限流 / MarkdownV2 转义 / 多 chat / 重试) |
| `test_notifier_feishu.py` | 51 | 飞书(签名 / 卡片 / 限流 / 业务错误码) |
| `test_notifier_email.py` | 88 | Email(SMTPResponseException 不重试 / TLS 自适应 / HTML 模板) |
| `test_subscriptions.py` | 63 | 规则 dataclass / match / filter_contents / 引擎集成 |
| `test_integration_mvp.py` | 12 | Phase 1 端到端(单源 + 单 notifier) |
| `test_integration_v2.py` | 22 | Phase 2 端到端(多源 + 订阅 + Trakt 占位 + CLI) |

合计 **468 用例,all pass**。

### Known Limitations

- ruff 7 + mypy 18 静态检查已知错待 v0.2.0 修复:7 个 ruff 错为 SIM103
  (dedup.py:100)、SIM105 (console.py:33)、3× N818 (`_TMDBTimeout` /
  `_TVDBTimeout` / `_TVDBRateLimited`)、F841 (test_dedup.py:579)、N802
  (`test_send_posts_to_sendMessage` 大写方法名);18 个 mypy 错主要为
  `import-untyped`(yaml stubs 未装)、`Cannot override class variable with
  instance variable`(SourceBase 的 `name` 在子类里需声明 `ClassVar`)、`no-any-return`、
  `union-attr` 等。本次 lint-cleanup-min 已用 `ruff --fix` 自动修掉 34 个;
  剩下 7 + 18 个手动修留给 v0.2.0-impl 任务。
- `serve` 命令尚未实装:`ContentPipeline` 完整可跑,APScheduler 封装完成,
  但 `serve` 子命令只是占位(打"未实现"就退)。生产用 cron / systemd +
  `run-once` 组合即可。
- Trakt 是占位实现:`fetch()` 返回空列表 + 1 条 WARN,
  不发任何网络请求。OAuth + 真端点等 Phase 3。
- 没有 Alembic 迁移:schema 变更依赖 `Base.metadata.create_all` 兜底,
  新表/新列需要手动 SQL。
- fuzzy 兜底未实现:跨源 ID + signature 都不命中时,直接视为"新内容";
  1k 量级不必要,后续可加 trigram 相似度。
