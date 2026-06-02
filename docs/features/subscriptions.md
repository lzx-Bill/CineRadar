# 订阅规则与关键词过滤

CineRadar 允许你写一组 **订阅规则**,在内容入库后、通知推送前,按
"内容类型 / 地区 / 题材 / 评分 / 年份 / 关键词" 过滤一次 — 只有命中至少
一条规则的新内容会推送到通知渠道。

- **多规则并存**:一条新内容可同时命中多条规则(每条规则独立发通知)。
- **短路语义**:规则内任意过滤项不满足即整条不命中(AND 关系)。
  ``keywords_exclude`` 命中即整条排除,优先级最高。
- **持久化**:被规则过滤掉的内容**仍然入库**到 ``content`` 表(只是不通知);
  方便你后续反查"被规则挡掉的内容"来调规则。

---

## 1. 配置位置

默认规则文件:

```
config/subscriptions.yaml
```

可以在 ``config/default.yaml`` 里的 ``subscriptions:`` 段改路径或整体禁用:

```yaml
subscriptions:
  enabled: true                  # false = 不过滤
  config_path: subscriptions.yaml  # 相对 config/ 的路径
```

如果 ``config_path`` 指向的文件不存在,CLI 会打一行 ``[WARN]`` 然后
**降级为不过滤**(不阻塞 run-once)。

---

## 2. YAML 格式

```yaml
subscriptions:
  - name: cn-hot-movies             # 必填,在文件内唯一
    enabled: true                    # 默认 true
    type_filter: [movie]             # movie | tv | anime;不写=不限
    regions: [CN]                    # ISO 3166-1 国家码;不写=不限
    genres: [动作, 科幻]              # 题材/类型关键词;任一命中即通过
    keywords_include: [科幻, 动作]   # 标题/概述包含任一即通过
    keywords_exclude: [恐怖, 血腥]   # 标题/概述包含任一即整条排除
    min_rating: 7.0                  # 最低评分(0-10);不写=不限
    year_min: 2024                   # 最小年份(含);不写=不限
    year_max: 2025                   # 最大年份(含);不写=不限
    notifiers: []                    # 限定渠道;空/省略=推给所有已启用渠道

  - name: jp-anime
    enabled: true
    type_filter: [anime]
    regions: [JP, KR]
    year_min: 2024
    notifiers: [telegram]            # 只推给 telegram
```

JSON 也支持,把外层换成数组或带 ``subscriptions`` 键的对象:

```json
{
  "subscriptions": [
    {"name": "r1", "type_filter": ["movie"], "min_rating": 7.0}
  ]
}
```

---

## 3. 字段详解

| 字段 | 类型 | 默认 | 含义 |
| --- | --- | --- | --- |
| `name` | str | 必填 | 规则唯一名(在文件内唯一,重复时取第一条) |
| `enabled` | bool | `true` | 规则开关;`false` 时整条不参与评估 |
| `type_filter` | list | `null` | 限定 `movie` / `tv` / `anime`;`null` = 不限 |
| `regions` | list | `null` | ISO 3166-1 国家码,如 `[CN, US, JP]`;`null` = 不限 |
| `genres` | list | `null` | 题材关键词;任一交集命中即通过;`null` = 不限 |
| `keywords_include` | list | `[]` | 标题/概述包含任一即通过;支持中英文 |
| `keywords_exclude` | list | `[]` | 标题/概述包含任一即整条排除(短路,优先级最高) |
| `min_rating` | float | `null` | 最低评分(0-10),低于此值排除;`null` = 不限 |
| `year_min` | int | `null` | 最小年份(含);`null` = 不限 |
| `year_max` | int | `null` | 最大年份(含);`null` = 不限 |
| `notifiers` | list | `[]` | 限定通知渠道名;空/省略 = 推给所有已启用渠道 |

### 空集语义

任意字段为 `null` 或 `[]` 都视为"不限制"。例如:

```yaml
- name: catch-all
  # 什么都没写,所有内容都命中
```

```yaml
- name: only-region
  regions: [JP]
  # 其它字段都视为"不限制",只要 origin_country 命中 JP 即可
```

### 地区匹配口径

Content 没有专门的 `region` 字段(各 source 字段名不一样),
匹配按以下顺序:

1. `raw_data` 里的 `origin_country` / `origin_countries` / `region` / `countries`
   (接受 list 或 "CN,US" / "CN|US" 字符串)
2. 否则看 `raw_data.original_language`,按内置表推国家码:
   `zh → {CN, TW, HK}` / `ja → {JP}` / `ko → {KR}` / `en → {US, GB, CA, AU}` ...
3. 都没有 → 视为"无地区信息",规则不命中

> 💡 **TMDB 实战**:TMDB 把 `origin_country` 放在 `production_countries` 字段里;
> 如果你看到的地区匹配不上,先 `raw_data` 里查实际字段名,再决定
> 扩展 `subscriptions._match_region` 还是改 source 适配器把字段
> 平铺到 `raw_data.origin_country`。

### 题材匹配口径

`content.genres` 因 source 而异:

- TMDB: `genre_ids: list[int]`(整数 ID,需要查表映射)
- AniList: `genres: list[str]`(英文标签)
- 其他: 自己看

引擎统一按:

- 字符串 → 大小写无关 `in` 判断
- 整数 → 与 wanted 里能解析成 int 的字符串比对

> 例:`genres: ["28"]` 能匹配到 `content.genres == [28, 12]`(TMDB 风格)。

---

## 4. 评估顺序(单条规则)

每条 enabled 规则对每条新内容按下表顺序评估,任一不过即 `False`:

1. `keywords_exclude` — 命中即排除(短路)
2. `type_filter` — 不在列表里 → 排除
3. `regions` — 不匹配 → 排除
4. `genres` — 没有交集 → 排除
5. `min_rating` — `vote_average` 为空 或 低于阈值 → 排除
6. `year_min` / `year_max` — `year` 为空 或 越界 → 排除
7. `keywords_include` — 非空但都不命中 → 排除

全部通过 → 命中。规则 `enabled=false` 时永不命中。

---

## 5. 在流水线里的位置

```
source.fetch()  →  dedup.upsert()  →  [订阅过滤]  →  通知去重  →  notifier.send()
                                  ↑ 新增
```

被规则过滤掉的内容**仍然写入** `content` 表(只是不进入通知环节),
记入 `RunResult.filtered`:

```
Pipeline result:
  fetched      = 25
  new          = 18
  deduplicated = 7
  filtered     = 12     ← 命中 0 条订阅规则的新内容
  notified     = 6
  failed       = 0
```

---

## 6. 调试技巧

### 6.1 一行 Python 评估单条规则

```python
from cineradar.subscriptions import SubscriptionRule, SubscriptionEngine
from cineradar.db_models import Content

rule = SubscriptionRule(name="debug", regions=["CN"], min_rating=7.0)
content = Content(type="movie", title="流浪地球", raw_data={"origin_country": ["CN"]})
print(SubscriptionEngine().match(content, rule))  # True
```

### 6.2 看"被规则挡掉"的内容

订阅过滤是"软过滤" — 内容仍在 `content` 表,所以直接 SQL 反查:

```python
from sqlalchemy import select
from cineradar.db_models import Content

async with factory() as session:
    rows = (await session.execute(
        select(Content).where(Content.signature == None)  # noqa: E711
    )).scalars().all()
```

或者干脆从 CLI 拉一次,然后用 SQLite 客户端打开 `data/cineradar.db` 看。

### 6.3 规则没生效?

按以下清单排查:

1. **YAML 缩进错**:YAML 对缩进敏感,列表项 `- ` 前面的空格要和上一行
   字段对齐。建议用 `python -c "import yaml; yaml.safe_load(open('config/subscriptions.yaml'))"`
   先做语法检查。
2. **字段名打错**:不认识的字段会被 `from_dict` 静默忽略 — 看下日志
   `subscriptions.unknown_type` 警告。
3. **地区匹配不上**:见上文"地区匹配口径"。`raw_data` 里没有
   `origin_country` 也没有 `original_language` → 规则必不命中。
4. **enabled=false**:`enabled` 默认 true,但复制旧规则时常被误关。
5. **type_filter 拼错**:写了 `["movies"]` 会被日志警告并丢弃 — 改回
   `["movie"]`。
6. **min_rating 把没评分的内容挡掉**:`vote_average is None` 的片子
   有 min_rating 限制时一律排除 — 这是预期行为;想要"无评分也通过"
   就别加 min_rating。

### 6.4 临时关闭整个过滤

```yaml
# config/default.yaml
subscriptions:
  enabled: false
```

或命令行(后续会加 `--no-subscription` flag,目前可改 YAML 后跑)。

---

## 7. API 速查

```python
from cineradar.subscriptions import (
    SubscriptionEngine, SubscriptionRule, load_rules, save_rules,
)

# 从 YAML 加载
rules = load_rules("config/subscriptions.yaml")
engine = SubscriptionEngine(rules=rules)

# 单条评估
ok = engine.match(content, rules[0])

# 批量过滤(返回 {rule_name: [content, ...]})
matched = engine.filter_contents(new_contents)

# 新增 / 保存
engine.add_rule(SubscriptionRule(name="r1", type_filter=["anime"]))
save_rules(engine.rules, "config/subscriptions.yaml")
```

### 与 ContentPipeline 集成

```python
from cineradar.pipeline import ContentPipeline

pipeline = ContentPipeline(
    source=...,
    notifiers=[...],
    deduplicator=...,
    db_session_factory=...,
    subscription_engine=engine,   # ← 新增参数;None = 不过滤
)
result = await pipeline.run()
print(result.to_table())
```

---

## 8. 相关代码

- `src/cineradar/subscriptions.py` — 规则 dataclass + 引擎
- `src/cineradar/pipeline.py` — `ContentPipeline.run` 集成点
- `config/subscriptions.yaml` — 示例规则
- `tests/test_subscriptions.py` — 63 个测试用例(单条/批量/流水线/CLI)
