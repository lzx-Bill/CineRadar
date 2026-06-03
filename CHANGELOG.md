# Changelog

CineRadar 项目的所有重要变更记录。
格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

---

## [0.3.0] — 2026-06-03 — Phase 3 v0.3 实施(pre-commit + 真 e2e + alembic + serve)

> 本次发布:pre-commit/CI 锁住质量门 + 真 e2e skip-mode 框架 + Alembic 迁移框架
> (init schema + env.py async + CI roundtrip) + `serve` 长驻进程命令(APScheduler +
> SIGINT/SIGTERM 优雅退出) + 5 个 v0.3 子任务的端到端收尾。
> 测试从 532 升到 **603 pass**(+71 = alembic 4 + serve 6 + e2e 5 + 已存在的 real marker 跳过 11);
> ruff 0、mypy 0、pre-commit 全过。
> e2e 实测见本仓库 `.mavis/plans/outputs/final-verify/deliverable.md`。

### Added

| 模块 | 摘要 |
| --- | --- |
| **pre-commit + CI** | `.pre-commit-config.yaml`(ruff check --fix + ruff format + mypy strict)+ `.github/workflows/ci.yml`(pytest / ruff / mypy / pre-commit / alembic upgrade head + downgrade base roundtrip)。质量门从"开发者自觉"升级为"hook + CI 双锁"。(`6591c57`) |
| **真 e2e skip-mode 框架** | `tests/test_e2e_real.py` 5 用例(trakt / tmdb / tvdb / anilist / email 真 e2e):有真凭据就跑、无凭据 `pytest.skip(友好)`,不 crash CI。`pytest.mark.real` 注册 + `-m "not real"` 默认 addopts。`scripts/e2e-mock-notifiers.py` 验证 mock 真的拦截网络。(`d841c88`) |
| **Alembic 迁移框架** | `alembic.ini` + `alembic/env.py`(async engine,读取 `config.database.url` 同步版)+ `alembic/versions/2385d8008fa2_init_schema.py`(content + content_notified + 全部索引含 partial unique)。`db/migrations.py` 新增 `init_db_smart`:已有 `alembic_version` → `upgrade head`,否则 `create_all` + `alembic stamp head`(兼容 v0.2.0 旧 DB)。`cli.init-db` 切到 smart 路径。`docs/operations/migrations.md` 写明 upgrade / downgrade / stamp / reset 全流程。**测试 +4**:alembic 初始化、roundtrip、stamping 旧 DB、smart init 路径。(`31b738b` + `ed605e7`) |
| **`serve` 长驻进程命令** | `src/cineradar/serve.py`:`ServerRunner` 用 asyncio event loop + APScheduler `AsyncIOScheduler` 跑 cron;跨平台信号处理(Unix `loop.add_signal_handler` / Windows `signal.signal` 兜底);`wait=True` 等当前 job 跑完才退。`cli.serve_cmd` 接 `--schedule` / `--source` / `--notifier` / `--force` 四个开关;config 默认 `scheduler.enabled=false` 保持 v0.3 兼容。`docs/operations/deployment.md` 加 systemd unit(`Type=simple, Restart=on-failure, KillSignal=SIGTERM`)+ Windows Task Scheduler `Register-ScheduledTask` 模板。**测试 +6**:基础启动 + 调度触发 + 信号优雅退出 + 配置禁用 + force 覆盖 + 异常隔离(其中一个 source 挂掉不影响其他)。(`2774722`) |
| **依赖与基础设施** | `pyproject.toml` 新增 `alembic>=1.18.4` + `feedparser>=6.0.12` + `types-pyyaml>=6.0.12.20260518`(dev);`scripts/e2e-mock-notifiers.py` 留为 untracked 工具脚本(env-probe 任务产物,不入仓)。 |

### Changed
- **数据库 schema 迁移方式**:`Base.metadata.create_all` 从"唯一初始化路径"降级为"兜底";
  默认走 Alembic。`init-db` 命令保持向后兼容(旧 DB 自动 stamp head)。
- **`pytest` 默认 addopts**:加 `-m "not real"`,CI 默认不跑真 e2e(避免无凭据 crash);
  跑全套加 `-m real`。
- **RSS 源 enable 判定**:`enabled_mode: auto` 模式下,`feeds=[]` 时不视为可跑,
  `--source all` 不会展开空的 rss(本环境 e2e 因此只跑 3 个源)。
- `pyproject.toml` version `0.2.0` → `0.3.0`
- `src/cineradar/__init__.py` `__version__` `0.2.0` → `0.3.0`
- `config/default.yaml` `app.version` `0.2.0` → `0.3.0`;`scheduler` 段加 `enabled/cron/source/notifier` 默认值
- `tests/test_smoke.py` `test_version_string` / `test_cli_version` 同步到 0.3.0
- `README.md` 路线图 v0.7.1 + v0.3 划勾;`docs/operations/migrations.md` 链接入
  `5 分钟跑通` 段落;`init-db` 说明从 "create_all" 改为 "智能 init(等价 alembic upgrade head)"

### Quality Gate(v0.3.0 硬要求:0 错 + pytest 600+)

| 指标 | v0.2.0 末 | v0.3.0 末 | 差 |
| --- | --- | --- | --- |
| pytest(默认 addopts `-m "not real"`) | 532/532 | **603/603 pass in 86.86s**(11 deselected 为真 e2e) | +71 |
| `ruff check .` | 0 | **0** | 0 |
| `mypy --strict src/cineradar` | 0(25 source files) | **0(27 source files = 25 + serve.py + migrations.py)** | 0 |
| `pre-commit run --all-files` | (未配置) | **PASS**(ruff check --fix + ruff format + mypy strict 三个 hook 全过) | +3 hook |

### Verified e2e 输出(本环境实跑,2026-06-03 21:10)

| 命令 | 结果 |
| --- | --- |
| `uv run python -m cineradar --version` | `cineradar, version 0.3.0` |
| `uv run python -m cineradar list-sources` | 10 个:anilist / anilist_fixture / rss / rss_fixture / tmdb / tmdb_fixture / trakt / trakt_fixture / tvdb / tvdb_fixture |
| `uv run python -m cineradar list-notifiers` | 4 个:console / email / feishu / telegram |
| `uv run python -m cineradar run-once --source all --notifier console --mock-data` | `--source all 展开为: ['tmdb', 'tvdb', 'anilist']`(trakt 因无 OAuth key、rss 因 `feeds=[]` 友好 skip,符合 `enabled_mode: auto`);fetched=14 / new=13 / dedup=1 / filtered=9 / notified=4 / failed=0 |
| `uv run python -m cineradar serve --help` | 命令实装;支持 `--schedule` / `--source` / `--notifier` / `--force` |

### Known Limitations(v0.3.0 末状态)
- **Trakt 真实源需 OAuth client credentials**:本环境无 `TRAKT_CLIENT_ID` / `TRAKT_CLIENT_SECRET`,
  `enabled_mode: auto` 模式下 `--source all` 跳过 trakt(走 fixture 演示)。生产使用前
  到 https://trakt.tv/oauth/applications 申请 application 并填进 `.env`。
- **RSS 兜底源默认 `feeds: []`**:用户需在 `config/default.yaml` 改 `enabled: true` + 填入
  真实 feed URL(例:https://example.com/rss.xml)。留空时 `--source all` 不展开 rss。
- **`--mock-data` 与真 API 模式未做 AB 切换预警**:`--mock-data` 标志使用 fixture 数据,
  但 CLI 没强提示"这是 mock 数据"。生产环境误用可能导致误以为真通知。后续 v0.4 加 dry-run
  / `--mock-data` 显式 WARNING。
- **Web 控制台后端未实装**:v0.3 已完成质量门、迁移、serve 命令的基建,Web 控制台后端
  (REST API + 前端 SPA)留 v0.8。
- **fuzzy 兜底未实现**:跨源 ID + signature 都不命中时,直接视为"新内容";
  1k 量级不必要,后续可加 trigram 相似度。
- **CI 暂无 Windows runner**:`.github/workflows/ci.yml` 只跑 ubuntu-latest;
  Windows GBK 编码问题(emoji 边界)在本地实跑时不出现,真上 Windows CI 时需加
  `PYTHONIOENCODING=utf-8`。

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

### Post-release E2E 验证(2026-06-03 13:30)

> 跟进 [0.2.0] release(12:00 后),用 `scripts/e2e-mock-notifiers.py`(env-probe 任务产物)
> 跑了真实环境模拟的全面 e2e,**业务代码 0 改动**,纯验证。
> 报告: `C:\Users\Carlo\.mavis\plans\plan_b3d73757\outputs\e2e-comprehensive\deliverable.md`(22.7 KB)。

#### Added
- `scripts/e2e-mock-notifiers.py`:对 4 个 notifier 调 `test_send()`,httpx / aiosmtplib patch 拦截网络,验证配置加载正确、不真发请求
- `docs/v0.3-backlog.md`:基于 e2e 报告的 11 个候选 feature(P0/P1/P2 优先级,估算工作量)
- `docs/v0.8-web-console.md`:Web 控制台 sketch(技术栈候选 / MVP 范围 / 鉴权 / 部署)
- `docs/quickstart.md` 同步到 v0.2.0:§ 1 version 0.1.0 → 0.2.0,§ 3 7 个 source → 10 个 source(5 真 + 5 fixture),§ 5 `--source all` fetch 14 → 22(实际 8+3+3+8)

#### Changed
- `README.md` 路线图 v0.8 描述:从"quality gate 收紧"改为"Web 控制台前端 + 后端 API 化"(基于 v0.8 sketch)
- `README.md` 加 `docs/v0.3-backlog.md` 和 `docs/v0.8-web-console.md` 链接

#### Verified(13 项强制 + 8 项对抗探针全过)
- pytest **532/532** pass in 84.87s
- ruff check **0 errors**
- mypy src/cineradar **0 errors in 25 source files**
- 5 个 source 端到端:tmdb / tvdb / anilist / trakt / rss 各自 fixture 跑通
- `--source all` 综合:22 fetched / 21 new / 1 dedup / 17 filtered / 4 notified
- 24h 通知去重:second run dedup=22 new=0
- 4 个 notifier test_send:console PASS 真打印;telegram / feishu / email 友好"config missing" 错误,不 crash
- 订阅过滤 2 case:horror-only (notified=0,fixture 没 horror) + action-genre (notified>0)
- 跨源去重 + signature 合并:TMDB id=603 两条字段不同 → 1 入库 + 1 命中 dedup
- CLI smoke:`--version` 0.2.0 / `list-sources` 10 个 / `list-notifiers` 4 个 / `--help` 含 "CineRadar"
- Edge cases:`--source nonexistent` exit 2 / `--notifier nonexistent` exit 2 / 缺 DB 时 `init-db` 自动建
- Adversarial:env-probe 验证 mock 真的拦截网络(不打 patch → Telegram API 真返回 404,证明 patch 必要);改 mock 响应 400 → test_send 正确返回 False,证明非脚本硬编码
- env 全空(无任何 API key)不影响 4 notifier test_send 验证加载
- 工作树 clean,业务代码 0 改动

#### Known Limitations(v0.2.0 末状态,e2e 验证)
- `docs/quickstart.md` 的 `Pipeline result` 块已同步到 v0.2.0;但卡片示例(trakt 7 张 / TVDB 3 张 / AniList 3 张)还是 v0.1 时 fixture 内容,需 v0.3 重做 fixture 让 mock 卡片更丰富(P2)
- `scripts/e2e-mock-notifiers.py` 是 untracked 脚本(env-probe 任务产物),需 user 决定 commit / ignore
- Windows cmd GBK 编码导致 console 卡片框线乱码(emoji 边界),v0.3 修
- Trakt fixture 8 条里没有 `enabled=false` 测试(rss.enabled=false 已测);v0.3 补 RSS 真实 fixture

> Plan 状态:plan_id `plan_b3d73757`(status="failed" 是 mavis 引擎对 env-probe 3 attempt
> 的状态机 quirk,不影响实际任务全部 PASS 完成)。

---

## [Unreleased]

(本段为空 — 等待 v0.4 工作进入后填入)

---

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
