# 开发流程与质量门

> 本文档说明 CineRadar 的本地开发 + CI 质量门使用方式。
> 对应配置文件: `.pre-commit-config.yaml` + `.github/workflows/ci.yml`。

CineRadar 锁住了三层质量门,任何一层 fail 都会阻断 PR 合并:

| 层 | 工具 | 范围 | 配置文件 |
| --- | --- | --- | --- |
| L1 格式 | `ruff format` | Python 源码(src/cineradar) | `pyproject.toml [tool.ruff]` |
| L2 静态检查 | `ruff check --fix` | Python 源码(src/cineradar) | `pyproject.toml [tool.ruff.lint]` |
| L3 类型检查 | `mypy --strict` | `src/cineradar/**` | `pyproject.toml [tool.mypy]` |
| L4 测试 | `pytest` | `tests/**`(532 用例) | `pyproject.toml [tool.pytest.ini_options]` |

L1-L3 同时跑在本地 pre-commit hook 和 GitHub Actions CI;
L4 只跑在 CI(本地 `pytest` 通过 venv 跑即可)。

---

## 1. 首次安装

```bash
# 1) 装项目依赖
uv sync --extra dev

# 2) 装 pre-commit(全局工具,与项目无关)
uv tool install pre-commit
```

> Windows + 沙盒用户注意:如果 `uv tool install pre-commit` 后跑
> `pre-commit run --all-files` 报 `CalledProcessError` 错
> (Windows wheel build bug),可以临时降级:`uv tool install 'pre-commit<3.0'`。
> 普通 Linux/macOS 开发者不会遇到这个问题。

---

## 2. 安装 git hook(让 commit 自动跑)

```bash
uv run pre-commit install
```

成功后 `git commit` 会自动在提交前跑 L1 + L2 + L3,失败则阻断 commit。

---

## 3. 手动跑全套 hook(不依赖 git)

```bash
uv run pre-commit run --all-files
```

输出示例(全部 PASS):

```
ruff check (--fix).......................................................Passed
ruff format..............................................................Passed
mypy (strict)............................................................Passed
```

---

## 4. 紧急绕过 hook

```bash
git commit --no-verify -m "wip: ..."
```

> **慎用**。CI 仍会跑同样的质量门,本地绕过只会把错误推迟到 PR 阶段。
> 适合场景:临时提交半成品代码到 feature 分支、修正 commit message 措辞等。

---

## 5. CI 配置(`.github/workflows/ci.yml`)

每次 push / PR 都会触发 CI,做四件事(顺序执行,任一失败即 fail):

1. `uv tool install pre-commit && uv run pre-commit run --all-files` — 跑 L1-L3
2. `uv run ruff check .` — 全量 lint(含 tests/、scripts/)
3. `uv run mypy src/cineradar` — 全量 type check
4. `uv run pytest -v` — 跑 532 测试

并发控制:同一 branch 的多次 push 会 cancel 旧 run(节省 CI 分钟)。

依赖缓存:`astral-sh/setup-uv@v3` 自动缓存 `~/.cache/uv`;外加
`actions/cache@v4` 缓存 `.ruff_cache` 和 `.mypy_cache` — 二次跑约 30s 出结果。

---

## 6. CI 失败的排查路径

### 6.1 pre-commit hook 失败

| 报错关键字 | 原因 | 修复 |
| --- | --- | --- |
| `ruff check (--fix) Failed` | 有 lint 错误未自动修 | 看输出里的 rule code(E/F/W/I/N/UP/B/SIM),改对应行 |
| `ruff format Failed` | 有未格式化文件 | hook 已自动 `--fix`,直接 `git add` 重新 commit |
| `mypy (strict) Failed` | 类型错误 | 看 `[error-code]`,按提示加 type hint / cast / `# type: ignore` |

### 6.2 CI 失败但本地通过

| 现象 | 原因 | 修复 |
| --- | --- | --- |
| CI ruff 报 `Found N errors`,本地 `uv run ruff check .` 没报 | 本地缓存了旧结果,或 ruff 版本漂移 | `rm -rf .ruff_cache && uv run ruff check .` 重跑 |
| CI mypy 报错本地不报 | 同上,mypy_cache | `rm -rf .mypy_cache && uv run mypy src/cineradar` |
| CI pytest fail | tests/ 有平台相关代码(例如 Windows-only path) | 看 traceback,定位 test,通常是 `pathlib.Path` 跨平台问题 |

### 6.3 缓存导致假阳性 / 假阴性

```bash
# 一次性清掉所有缓存
rm -rf .ruff_cache .mypy_cache .pytest_cache

# 重跑
uv run pre-commit run --all-files
uv run pytest
```

---

## 7. 在 CI 跑通前,如何快速"绿一次"?

1. 看 CI 日志最后一个 fail step
2. 复制对应命令到本地跑:
   ```bash
   uv run pre-commit run --all-files
   uv run ruff check .
   uv run mypy src/cineradar
   uv run pytest
   ```
3. 修到本地全绿 → push → CI 应该同结果

---

## 8. 维护 checklist

新增模块 / 大改 refactor 后,确认:

- [ ] `pyproject.toml [tool.ruff.lint] select` 覆盖了用到的语法
- [ ] `pyproject.toml [tool.mypy]` 没有新增 ignore,保持 `strict = true`
- [ ] 新增第三方依赖时,把类型 stub 加到 `[dependency-groups] dev`(如 `types-requests`)
- [ ] 跑一次 `uv run pre-commit run --all-files` 全绿再 push

---

## 9. 相关文档

- [quickstart.md](../quickstart.md) — 5 分钟跑通
- [deployment.md](deployment.md) — 生产部署(systemd / Task Scheduler / Docker)
- [architecture/overview.md](../architecture/overview.md) — 系统架构
