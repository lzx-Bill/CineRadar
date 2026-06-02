# 架构总览

> 模块入口:`src/cineradar/pipeline.py`(`ContentPipeline`)
> 状态:Phase 2 完成(3 个真实源 + 4 个通知 + 订阅 + 跨源去重)

本文档回答三个问题:

1. CineRadar 内部由哪几层组成,各自负责什么?
2. 一次 `run-once` 命令背后发生了什么?
3. 各模块的边界在哪,扩展一个新 source / notifier 要改哪些文件?

---

## 1. 模块全景

```mermaid
flowchart TB
    CLI[cli.py<br/>click 命令] --> PL[pipeline.py<br/>ContentPipeline]
    CLI --> CFG[config.py<br/>YAML + .env 加载]
    CLI --> SR[SourceRegistry]
    CLI --> NR[NotifierRegistry]

    PL --> Sources[sources/*<br/>SourceBase 子类]
    PL --> DD[dedup.py<br/>Deduplicator]
    PL --> SE[subscriptions.py<br/>SubscriptionEngine]
    PL --> DB[db.py / db_models.py]
    PL --> Notifiers[notifiers/*<br/>NotifierBase 子类]

    Sources -->|fetch → Content list| PL
    DD -->|upsert → Content| DB
    SE -.加载.-> SYAML[config/subscriptions.yaml]
    Notifiers -->|send → bool| PL
    Notifiers -->|record| DB

    classDef ext fill:#fef3c7,stroke:#d97706
    class Sources,Notifiers ext
```

各层职责一句话:

| 层 | 路径 | 职责 |
| --- | --- | --- |
| CLI | `src/cineradar/cli.py` | 解析参数、调 `ContentPipeline.run()`、把 `RunResult` 渲染成表格 |
| Config | `src/cineradar/config.py` | 合并 `default.yaml` + `local.yaml` + `.env`,产出 `CineRadarConfig` |
| Source | `src/cineradar/sources/{tmdb,tvdb,anilist,trakt}.py` | 调外部 API,字段映射成 `Content` 列表 |
| Dedup | `src/cineradar/dedup.py` | 计算 signature、查 / 合并 / 写 `content` 表 |
| Subscription | `src/cineradar/subscriptions.py` | 加载 YAML 规则,评估每条新内容 |
| DB | `src/cineradar/db.py` + `db_models.py` | SQLAlchemy async 引擎,提供 `session_factory` |
| Notifier | `src/cineradar/notifiers/{console,telegram,feishu,email}.py` | 调外部 IM / SMTP,记录到 `content_notified` |
| Pipeline | `src/cineradar/pipeline.py` | 串联 fetch → dedup → filter → notify |
| Scheduler | `src/cineradar/scheduler.py` | APScheduler 封装(`serve` 命令目前是占位) |

---

## 2. 一次 `run-once` 的数据流

```mermaid
sequenceDiagram
    participant U as User
    participant CLI as cli.py
    participant P as ContentPipeline
    participant S as Source
    participant D as Deduplicator
    participant DB as content 表
    participant SE as SubscriptionEngine
    participant N as Notifier
    participant NDB as content_notified 表

    U->>CLI: run-once --source tmdb --notifier telegram
    CLI->>CLI: load_config() + init_engine()
    CLI->>P: ContentPipeline(sources, notifiers, dedup, factory, sub_engine)
    CLI->>P: await pipeline.run()
    P->>S: source.fetch()
    S-->>P: list[Content]
    loop 每条 Content
        P->>D: dedup.upsert(content)
        D->>DB: SELECT 跨源 ID / signature
        D->>DB: INSERT 或 UPDATE
        D-->>P: (content, created)
    end
    Note over P: new = created=True 的条数
    P->>SE: filter_contents(new_candidates)
    SE-->>P: {rule_name: [content, ...]}
    Note over P: filtered = 未命中的新内容
    loop 每条通过订阅的内容
        P->>DB: SELECT 24h 内同 notifier 成功记录
        Note over P: 跳过已通知过的
        loop 每个 notifier
            P->>N: notifier.send(content)
            N-->>P: bool
            P->>NDB: INSERT status=success/failed
        end
    end
    P-->>CLI: RunResult(fetched, new, dedup, filtered, notified, failed)
    CLI-->>U: 打印表格 + 退出码
```

关键不变量:

- **不漏不重**:同一条 `content` 在 24h 内通过同一 `notifier` 成功发送,
  下次 `run` 会跳过(查 `content_notified` 表)。重试 notifier 失败时,
  `status=failed` 也写入表,便于诊断,但**不**抑制下次重试。
- **异常隔离**:`source.fetch()` 抛错 → 当 source 当轮结果视为空,继续下一 source;
  `notifier.send()` 抛错 → 当条 `failed += 1`,继续下一条;
  `dedup.upsert()` 抛错 → 当条计入 `errors`,继续下一条;
  所有异常都被 `_safe_send` / `pipeline.source_failed` / `pipeline.upsert_failed`
  结构化日志记录。
- **可重入**:`ContentPipeline` 是无状态对象(只持有 sources / notifiers /
  dedup / factory / sub_engine 引用),可反复调 `run()`,不污染。
  数据库 + 通知历史表保证跨调用的去重。

---

## 3. 多源模式

`ContentPipeline` 同时支持 `source=...` 单源和 `sources=[...]` 多源。
两种方式在内部都归一化为 `self._sources: list[SourceBase]`,
`run()` 对每个 source 顺序跑 `_run_single_source()`,
最终聚合成顶层 `RunResult`,每个 source 的明细放在
`RunResult.per_source` 里(便于诊断哪个 source 慢 / 哪个全是 dedup)。

```python
result = await pipeline.run()
print(result.fetched, result.new, result.notified)
print(result.per_source)  # {"tmdb": RunResult(...), "tvdb": RunResult(...), ...}
```

`ContentPipeline.__init__` 会对同名 source 去重(避免同一源被无意义跑两遍),
重复名打 warning。

CLI 用 `--source all` 走另一条路:展开为 `config.sources` 里所有
`enabled=true` 的源名,再走 `_build_real_source()` / `_build_mock_source()`
构造。

---

## 4. 关键边界

### 4.1 Source 边界

```python
# src/cineradar/sources/base.py
class SourceBase(ABC):
    name: ClassVar[str] = ""
    async def fetch(self) -> list[Content]: ...
```

**Source 只负责"拉 + 映射"**:
- 调外部 API
- 解析 + 字段映射成 `Content`
- 失败时抛 `SourceError`(不返回部分结果)
- **不做**去重、订阅过滤、通知

要加一个新 source(TMDB / TVDB / AniList / Trakt 之外),照下面 4 步:
1. 新建 `src/cineradar/<name>.py`,继承 `SourceBase`
2. 写 `name = "<name>"` 类属性 + `async def fetch()`
3. 用 `@register_source` 装饰器
4. 在 `src/cineradar/sources/__init__.py` 加 import
5. (可选) 在 `pipeline.py` 的 `MOCK_SOURCE_MAPPING` 加 fixture 映射
6. (可选) 在 `pipeline.py` 的 `_build_real_source` 加专属构造分支

### 4.2 Notifier 边界

```python
# src/cineradar/notifiers/base.py
class NotifierBase(ABC):
    name: ClassVar[str] = ""
    async def send(self, content: Content) -> bool: ...
```

**Notifier 只负责"渲染 + 发"**:
- 把 `Content` 渲染成平台特定格式(MarkdownV2 / 飞书卡片 / HTML 邮件)
- 发,返回 `True` / `False`(失败**不**抛异常,让 pipeline 继续)
- (可选) 实现 `async def test_send(self) -> bool` 给 `test-notify` 命令用

**不要**在 notifier 里做去重(那是 `content_notified` 表的工作),
也不要轮询(那是 scheduler 的事)。

要加一个新 notifier(Discord / 微信 / 钉钉),照下面 4 步:
1. 新建 `src/cineradar/notifiers/<name>.py`,继承 `NotifierBase`
2. 写 `name = "<name>"` 类属性 + `async def send()` + (可选) `test_send()`
3. 用 `@register_notifier` 装饰器
4. 在 `src/cineradar/notifiers/__init__.py` 加 import

### 4.3 Pipeline 边界

`ContentPipeline` 是**组装层**,不在内部做:
- 字段映射(那是 source 的事)
- 签名计算(那是 `dedup.py` 的事)
- 规则评估(那是 `subscriptions.py` 的事)

它只负责"按顺序调 + 异常隔离 + 统计 + 记录通知历史"。

### 4.4 持久化边界

数据库只在两个地方被写:
1. `Deduplicator.upsert()` 写 `content` 表(单事务,失败回滚)
2. `ContentPipeline._record_notification()` 写 `content_notified` 表(单行 INSERT)

跨源 ID 唯一性由 `db_models.py` 的 partial unique index 在数据库层兜底
(应用层去重失败时不会脏数据)。

---

## 5. 调度(scheduler)

`scheduler.py` 包装了 APScheduler 的 `AsyncIOScheduler`,提供 `add_cron` /
`add_interval` / `start` / `shutdown` 四个方法。

**当前状态**:`serve` 命令只是占位(打一行"尚未实现"就退出)。
Phase 2 还没把 scheduler 真正接到 `run-once`,原因是
`run-once` 的参数太多(--source / --notifier / --region / --language /
--days-back / --mock-data / --subscriptions),而 scheduler 需要的是
**预先配置好**的任务。

**未来用法(Phase 3 设计,还没写代码)**:

```yaml
# config/default.yaml
sources:
  tmdb:
    enabled: true
    schedule: "0 8 * * *"   # 每天 8 点
    options:
      region: CN
      language: zh-CN
notifiers:
  telegram:
    enabled: true
```

`uv run python -m cineradar serve` 会读 `config.sources.*.schedule`,
为每个 enabled source 注册一个 cron job,跑
`ContentPipeline.run()` 走对应的 source + 所有 enabled notifier。

目前**生产用法**是 crontab + `run-once` 组合,见
[`docs/operations/deployment.md`](../operations/deployment.md)。

---

## 6. 配置加载

```mermaid
flowchart LR
    D[config/default.yaml] --> M[merged dict]
    L[config/local.yaml] --> M
    M --> V[CineRadarConfig 校验]
    E[.env] --> ES[EnvSettings]
    ES -->|单值覆盖| V
    V --> CFG[load_config() 返回]
```

优先级:**`.env` > `local.yaml` > `default.yaml`**。

`.env` 只覆盖"叶子值"(log_level / log_format / database_url / timezone),
结构(sources / notifiers / scheduler / subscriptions 段)由 YAML 提供。

`load_config()` 从 CWD 向上找 `config/default.yaml` 找配置根目录,
所以在 `cineradar/` 项目根目录、`cineradar/docs/` 子目录跑 `cineradar` 命令
都能找到配置。

---

## 7. 错误处理

异常体系(`src/cineradar/exceptions.py`):

| 异常 | 抛出方 | CLI 行为 |
| --- | --- | --- |
| `SourceError` | 任何 `source.fetch()` 失败(网络 / 解析 / 限流耗尽) | 当 source 当轮视为空,不阻塞其它 source |
| `NotifierError` | notifier 配置缺失 | CLI 退出码 2,提示"在 .env 设置 XX" |
| `PipelineError` | `Deduplicator.upsert` 失败(包内层 SQLAlchemy 异常) | 当条计入 `errors`,继续后面内容 |
| `DatabaseError` | 引擎创建失败 | CLI 退出码 2 |
| `CineRadarError` | 上述所有异常的基类 | — |

CLI 层(`cli.py`)对所有 catch-all 异常兜底打 stderr + 退出码 1,
不暴露 stack trace(用户看 stack trace 也没用),只暴露人话。

---

## 8. 扩展阅读

- 跨源去重算法:[`dedup.md`](dedup.md)
- 订阅规则详细:[`../features/subscriptions.md`](../features/subscriptions.md)
- 数据源适配器:[`../sources/`](../sources/)
- 通知渠道:[`../notifiers/`](../notifiers/)
- 部署选项:[`../operations/deployment.md`](../operations/deployment.md)
