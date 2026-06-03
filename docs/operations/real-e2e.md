# 真 e2e 测试指南(skip-mode 框架)

> 本文档说明 CineRadar "真 e2e" 测试套件的跑法、API key 申请、skip-mode
> 行为,以及 nightly CI 集成。配套源码:`tests/e2e/real/`。

## 1. 什么是 "真 e2e"?

CineRadar 的常规 `tests/` 套件(532 用例)全部用 `respx` mock HTTP、用
`aiosmtplib` mock SMTP,不依赖任何真实第三方服务。这意味着:

- ✅ CI 永远绿、跑得快(秒级)
- ❌ 不能验证真实 API 是否真在跑、key 是否还有效、协议是否变了
- ❌ 通知渠道的"端到端" 永远只是单元测试

**真 e2e 测试** (`tests/e2e/real/`) 填补这个 gap:有真实 API key 时
**调真接口**,没 key 时**自动 skip**(不 fail,exit code 0)。配 key 之前
不影响任何人,配 key 之后立刻变成真 e2e 验证。

## 2. 跑法速查

| 命令 | 行为 |
| --- | --- |
| `uv run pytest` | 跑默认测试套(默认排除 `real` marker,与本地/CI 一致) |
| `uv run pytest -m "not real"` | 显式跑非真 e2e 测试(同上) |
| `uv run pytest -m real` | 只跑真 e2e。无 key → 全部 SKIPPED;有 key → 真跑 |
| `uv run pytest tests/e2e/real/` | 同上(显式路径) |
| `uv run pytest -m real -v` | 详细输出每个真 e2e test 的 skip / pass |

**关键点**:`pyproject.toml` 的 `addopts` 含 `-m "not real"`,所以 `pytest`
默认**不会**跑真 e2e。pyproject 已经注册了 `real` marker,不会被
`--strict-markers` 警告。

## 3. skip-mode 行为

每个真 e2e test 文件第一行:
```python
pytestmark = pytest.mark.real
```

这给文件里所有 test 加上 `real` 标记,触发 `addopts` 的 `-m "not real"`
过滤。

具体 skip 行为由 `tests/e2e/real/conftest.py` 的 `skip_if_no_env` 工厂
fixture 控制:

```python
def test_real_trakt_trending(skip_if_no_env):
    skip_if_no_env("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET")
    # 没设 env → pytest.skip("skip real e2e: missing env [...]")
    # 设了 env  → 继续执行下面的真 API 调用
    items = asyncio.run(client.get_movies_trending(limit=10))
    assert len(items) >= 1
```

**关键设计**:

- **缺一不可**:多个 env 变量时,任何一个缺失/空串都会 skip。
- **空串 = 缺失**:`os.environ.get(name, "").strip()` — 防止"以为设了"
  的情况(`KEY=` 形式会失败)。
- **exit 0**:skip 在 pytest 里算"通过"(0),所以没配 key 也能 nightly
  跑绿。
- **可在 test 内多次调用**:工厂是对象,不像 fixture 只能 yield 一次。

## 4. 各 API key 申请链接

| 渠道 | 变量 | 申请入口 | 备注 |
| --- | --- | --- | --- |
| TMDB | `TMDB_API_KEY` / `TMDB_BEARER_TOKEN` | https://www.themoviedb.org/settings/api | 立即批准,免费 |
| TVDB | `TVDB_API_KEY` / `TVDB_PIN` | https://thetvdb.com/api-information | v4 需注册账号 + 申请项目 |
| AniList | `ANILIST_TOKEN` | https://anilist.co/settings/developer | 公开 API 实际无需 token |
| **Trakt** | `TRAKT_CLIENT_ID` / `TRAKT_CLIENT_SECRET` | https://trakt.tv/oauth/applications/new | "Application Type" 选 **Generic** |
| Bangumi | `BANGUMI_TOKEN` | https://bgm.tv/dev/app | 需要管理员审批(几小时~几天) |
| **Telegram** | `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` | Bot: https://t.me/BotFather(发送 `/newbot`)<br>Chat ID: 私聊 @userinfobot / 群 @RawDataBot | token 形如 `123456:ABC-DEF...` |
| **飞书** | `FEISHU_WEBHOOK_URL` (+ `FEISHU_WEBHOOK_SECRET`) | 群设置 → 群机器人 → 添加机器人 → 自定义机器人 | 完整 URL,启用签名校验时配 secret |
| Discord | `DISCORD_WEBHOOK_URL` | 服务器设置 → 集成 → Webhook → 新 Webhook |  |
| **SMTP** | `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_TO` | Gmail: https://myaccount.google.com/apppasswords<br>QQ: 邮箱设置 → 账户 → 开启 SMTP 服务 → 生成授权码<br>企业邮箱:管理员分配 | 端口:587=STARTTLS, 465=SSL, 25=明文 |

加粗 = 已实现真 e2e(`tests/e2e/real/` 里 4 个文件覆盖)。

## 5. 现有真 e2e 测试覆盖

| 文件 | 测试数 | 验证内容 | 触发 env |
| --- | --- | --- | --- |
| `test_real_trakt.py` | 2 | `/movies/trending` + `/movies/popular` 端点返回 ≥1 部 | `TRAKT_CLIENT_ID` + `TRAKT_CLIENT_SECRET` |
| `test_real_telegram.py` | 2 | `test_send` + 30 连发限流(应全过 25/秒滑窗) | `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` |
| `test_real_feishu.py` | 2 | `test_send` + 6 连发限流(应全过 5/秒) | `FEISHU_WEBHOOK_URL` |
| `test_real_email.py` | 2 | `test_send` + 3 连发(SMTP 重试 + 多收件人) | `SMTP_*` 6 个变量 |
| `test_real_skip_mode.py` | 3 | 框架本身:`SkipIfNoEnv.has / __call__` 行为 | 不需要(纯单元,验证 skip 语义) |
| **合计** | **11** |  |  |

## 6. 本地跑真 e2e 的例子

```bash
# 1) 配 .env
cat >> .env <<EOF
TRAKT_CLIENT_ID=your_id
TRAKT_CLIENT_SECRET=your_secret
TELEGRAM_BOT_TOKEN=123:ABC
TELEGRAM_CHAT_ID=1001
FEISHU_WEBHOOK_URL=https://open.feishu.cn/hook/xxx
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USERNAME=you@gmail.com
SMTP_PASSWORD=app-password-here
SMTP_FROM=you@gmail.com
SMTP_TO=you@gmail.com
EOF

# 2) 跑真 e2e(只跑配了 key 的渠道)
uv run pytest -m real -v

# 输出示例(假设全配):
# tests/e2e/real/test_real_trakt.py::test_real_trakt_trending PASSED
# tests/e2e/real/test_real_trakt.py::test_real_trakt_popular  PASSED
# tests/e2e/real/test_real_telegram.py::test_real_telegram_send PASSED
# tests/e2e/real/test_real_telegram.py::test_real_telegram_rate_limit PASSED
# tests/e2e/real/test_real_feishu.py::test_real_feishu_send PASSED
# tests/e2e/real/test_real_feishu.py::test_real_feishu_rate_limit PASSED
# tests/e2e/real/test_real_email.py::test_real_email_send PASSED
# tests/e2e/real/test_real_email.py::test_real_email_rate_limit PASSED
# ============== 8 passed, 3 deselected, 0 failed in XX.XXs ==============

# 3) 部分没配(例如没 SMTP):
# tests/e2e/real/test_real_email.py::test_real_email_send SKIPPED
# tests/e2e/real/test_real_email.py::test_real_email_rate_limit SKIPPED
# exit code 仍为 0
```

## 7. CI 集成(`.github/workflows/ci.yml`)

CI 拆成 **两个 job**:

### 7.1 `test` job(push / PR 触发)

- 跑 L1-L4 全套质量门(ruff / mypy / pre-commit / pytest)
- `pytest` 显式加 `-m "not real"`(虽然 addopts 已含,这里写明便于阅读)
- **不依赖任何 secrets**,所有人都能绿
- 跑速 ~30s

### 7.2 `real-e2e` job(nightly + 手动)

- `if: github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'`
  → **只在 cron 触发**和**手动 dispatch**时跑,PR 不跑
- 依赖 `test` job 通过
- 从 `secrets.*` 注入所有 key(env 段),没配则为空串
- 跑 `uv run pytest -m real -v`,30 分钟超时
- 全部 skip 算绿;部分失败 → job 红,真 e2e 必须修

**nightly cron**:
```yaml
on:
  schedule:
    - cron: "0 2 * * *"  # 每天 02:00 UTC(北京时间 10:00)
```

**配置 secrets**:
在 GitHub repo → Settings → Secrets and variables → Actions,加:
`TRAKT_CLIENT_ID` / `TRAKT_CLIENT_SECRET` / `TELEGRAM_BOT_TOKEN` /
`TELEGRAM_CHAT_ID` / `FEISHU_WEBHOOK_URL` / `SMTP_HOST` / `SMTP_PORT` /
`SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_TO`。

任何 secret 没配 → 那个渠道的 test 全部 SKIPPED,不影响其他渠道或
job 整体绿色。

## 8. 常见问题

### 8.1 `pytest -m real` 全部 SKIPPED,正常吗?

正常。在没配 env 的机器上,这是 skip-mode 框架的预期行为:既不报错,
又告诉了用户"想激活就配 key"。

### 8.2 想让某个 test 在没 key 时也跑(走 mock 路径)?

```python
def test_trakt_with_or_without_key(skip_if_no_env):
    if not skip_if_no_env.has("TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET"):
        # mock 路径
        return mock_fallback()
    # 真 API 路径
    return real_call()
```

`has()` 纯探测不抛 skip,适合"双路径"实现。

### 8.3 真 e2e fail 怎么排查?

1. 看 pytest 输出里的 `tenacity` 重试栈 — 通常是网络/限流/认证错
2. 对照 `.env.example.real`(如果有)确认 env 变量名拼写
3. 手动 curl 一次,排除是 CineRadar 代码还是真服务问题
4. Telegram 限流 30/秒,飞书 5/秒,Trakt 1000/5min — 限流测试调了
   30 / 6 / 3 数量,刚好贴近/略超阈值,故意验证限流器兜底

### 8.4 加新的真 e2e test?

1. 在 `tests/e2e/real/` 加 `test_real_<name>.py`
2. 顶部 `import pytest` + `pytestmark = pytest.mark.real`
3. 每个 test 第一行 `def test_x(skip_if_no_env):` + 函数体首行
   `skip_if_no_env("YOUR_ENV_VAR", ...)`
4. 加一个 `test_real_skip_mode.py` 风格的 unit test 验证 `has` /
   `__call__` 行为
5. 跑 `uv run pytest -m real tests/e2e/real/test_real_<name>.py -v`
   验证
6. 跑 `uv run pytest` 验证默认排除该文件后 532/532 仍绿

## 9. 相关文档

- [development.md](development.md) — 本地开发 + CI 质量门
- [deployment.md](deployment.md) — 生产部署
- [quickstart.md](../quickstart.md) — 5 分钟跑通
- `.env.example` — env 变量模板(完整列表 + 申请链接)
