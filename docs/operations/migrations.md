# 数据库迁移

> CineRadar v0.3+ 用 [Alembic](https://alembic.sqlalchemy.org/) 管理 schema 变更。
> 老的 `Base.metadata.create_all` 兜底仍保留在 `cineradar init-db` 命令里(向后兼容)。

## 1. 概览

| 场景 | 用什么 |
| --- | --- |
| 日常开发,改了 `db_models.py` 加字段 | `alembic revision --autogenerate` |
| 应用所有待定 migration | `alembic upgrade head` |
| 紧急回滚 1 个 revision | `alembic downgrade -1` |
| 重置 dev DB 到空 | `alembic downgrade base` |
| 首次启动 / demo 模式 | `cineradar init-db`(智能路径) |

> **重要**:日常**不要**直接调 `Base.metadata.create_all` 来"快速建表"。
> 用 alembic,这样 schema 变更可追溯、可回滚,生产部署一致。

---

## 2. 快速开始

### 2.1 升级到最新 schema

```bash
uv run alembic upgrade head
```

读 `DATABASE_URL`(同 `cineradar init-db` 的优先级:.env > local.yaml > default.yaml),
应用所有待定的 migration。输出形如:

```
INFO  [alembic.runtime.migration] Running upgrade  -> 2385d8008fa2, init schema
```

### 2.2 首次启动 demo(智能 init)

老的 v0.2.0 路径 `Base.metadata.create_all` 仍然能用:

```bash
uv run python -m cineradar init-db
```

`init-db` 是**智能**的:
- DB 已有 `alembic_version` 表 → 跑 `alembic upgrade head`
- DB 没有 `alembic_version` 表(首次启动 / pre-alembic 旧 DB)
  → `create_all` 兜底(幂等)+ `alembic stamp head` 标记到 head

这样:
- 新用户:`init-db` 走 `create_all` 路径,等价于 v0.2.0 体验
- 老用户:已有 DB 也能 `init-db`,create_all 不重复建表(幂等),
  之后跑 `alembic upgrade head` 也能正常工作
- CI:`alembic upgrade head` 用临时 DB 跑迁移(见 § 4)

---

## 3. 新增 migration(改了 `db_models.py` 之后)

### 3.1 改 model

比如给 `Content` 加个 `image_url: Mapped[str | None]`,改
`src/cineradar/db_models.py`。

### 3.2 自动生成 migration

```bash
uv run alembic revision --autogenerate -m "add content.image_url"
```

这会在 `alembic/versions/` 下生成 `xxxx_add_content_image_url.py`,
内含 `upgrade()`(加列)和 `downgrade()`(删列)。

**必须 review 生成的 migration**,autogenerate 不是万能的:
- 列重命名会被检测成"删 + 加"(丢数据)— 改 `op.alter_column` 手动 rename
- 复杂约束 / 索引可能要手写
- `server_default` / `nullable` 变更要核对

### 3.3 本地验证

```bash
# 1) 升级到 head(应用你的 migration)
uv run alembic upgrade head

# 2) 跑测试
uv run pytest

# 3) 验证可逆
uv run alembic downgrade -1     # 回滚你刚加的 migration
uv run alembic upgrade head     # 再升回去

# 4) CI 会跑同样的 roundtrip
```

### 3.4 提交

把 `alembic/versions/xxxx_*.py` 跟 `db_models.py` 一起 commit。
**不要** commit 一个空 migration(autogenerate 检测不到变化时会生成空文件)。

---

## 4. CI 集成

`.github/workflows/ci.yml` 在 `pytest` 之前跑两个 alembic 检查:

```yaml
- name: alembic upgrade head (smoke)
  run: |
    TMPDB=$(mktemp -u /tmp/cineradar-ci-XXXXXX.db)
    DATABASE_URL="sqlite+aiosqlite:///$TMPDB" uv run alembic upgrade head
    rm -f "$TMPDB"

- name: alembic downgrade -> upgrade roundtrip
  run: |
    TMPDB=$(mktemp -u /tmp/cineradar-ci-XXXXXX.db)
    DATABASE_URL="sqlite+aiosqlite:///$TMPDB" uv run alembic upgrade head
    DATABASE_URL="sqlite+aiosqlite:///$TMPDB" uv run alembic downgrade base
    DATABASE_URL="sqlite+aiosqlite:///$TMPDB" uv run alembic upgrade head
    rm -f "$TMPDB"
```

- **smoke step**:验证 migration 在空 DB 上能跑通(防止"忘记 import"或
  "忘了 commit migration")
- **roundtrip step**:验证 `downgrade()` 写得对(防止"生产 rollback 爆了"
  这种事)

两个都用临时 SQLite,默认 dev DB 不受影响。

---

## 5. 生产部署流程

### 5.1 标准升级

```bash
# 1) 备份(永远)
cp data/cineradar.db data/cineradar.db.bak-$(date +%F)

# 2) 拉新代码 + 装依赖
git pull
uv sync

# 3) 应用 migration
uv run alembic upgrade head

# 4) 重启服务(systemd / cron / 容器编排)
sudo systemctl restart cineradar.timer
```

### 5.2 紧急回滚

如果新 migration 有 bug,需要回滚:

```bash
# 回滚 1 个 revision
uv run alembic downgrade -1

# 或者回滚到具体 revision
uv run alembic downgrade 2385d8008fa2
```

回滚后**必须**也要回滚代码(`git checkout <last-good-tag>`)— schema
和 code 是绑定的。

### 5.3 大表 ALTER 注意事项

加列 / 建索引在大表上可能锁表。SQLite 上 alembic 默认用
`batch_alter_table`(见 `alembic/env.py` 的 `render_as_batch=True`),
PostgreSQL 上大表 ALTER 考虑:
- 加列:用 `IF NOT EXISTS` + 不带 default,分批回填
- 建索引:用 `CONCURRENTLY`(`op.execute("CREATE INDEX CONCURRENTLY ...")`)

---

## 6. 常见问题

### 6.1 "table already exists"

`alembic upgrade head` 跑到一半报"table X already exists"。
原因:DB 是 pre-alembic(`create_all` 建的),已经有 `content` 等表。

解决:
- 短期:`alembic stamp head` 把 DB 标记为最新(跳过 CREATE TABLE)
- 长期:用 `cineradar init-db` 的智能路径(自动检测并 stamp)

### 6.2 改了 `db_models.py` 但忘了 autogenerate

`alembic check` 会发现 metadata 跟 DB 不一致:

```bash
uv run alembic check
# 报:New upgrade operations detected: add column content.image_url
```

解决:跑 § 3 的流程。

### 6.3 多人协作时 migration 冲突

两个 PR 都加了 migration,都指向 `head` → rebase 后 conflict。

解决:把后合入的那个 rebase 到前一个的 head:

```bash
# 拿到前一个 PR 的 migration hash
git log --oneline alembic/versions/

# 改自己的 migration:
# revision = 'my_new_rev'
# down_revision = 'the_other_pr_rev'  # 而不是上一个 head
```

---

## 7. 相关文件

| 文件 | 作用 |
| --- | --- |
| `alembic.ini` | alembic CLI 配置(script_location 等) |
| `alembic/env.py` | migration 运行时环境(加载 `Base.metadata` + `DATABASE_URL`) |
| `alembic/versions/*.py` | 每次 schema 变更一个文件(up + down) |
| `alembic/script.py.mako` | migration 模板(autogenerate 用) |
| `src/cineradar/migrations.py` | `init_db_smart` 等 helper,被 CLI 调 |
| `src/cineradar/db_models.py` | SQLAlchemy ORM 定义(autogenerate 的源) |
| `tests/test_alembic_migration.py` | migration roundtrip + 智能 init 测试 |

---

## 8. 参考

- [Alembic 官方文档](https://alembic.sqlalchemy.org/en/latest/)
- [Autogenerate 教程](https://alembic.sqlalchemy.org/en/latest/autogenerate.html)
- [SQLAlchemy 2.0 迁移指南](https://docs.sqlalchemy.org/en/20/changelog/migration_20.html)
- CineRadar v0.2.0 release notes: [CHANGELOG.md](../../CHANGELOG.md)
