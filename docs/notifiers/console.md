# Console 通知渠道(Stdout)

> 模块: `src/cineradar/notifiers/console.py`
> 注册名: `console`
> 状态: ✅ 完整

`ConsoleNotifier` 把 `Content` 渲染成"卡片"打到 **stdout**,无外部依赖,
不调任何网络。是 `--mock-data` 演示、本地调试的标配。

---

## 1. 用途

- **mock 演示** — 没任何 API key 也能看完整体验
- **本地调试** — 看 `ContentPipeline` 渲染出来的卡片长什么样
- **CI smoke test** — 在无头 CI 跑一次 `run-once`,验证 pipeline 通畅
- **配合 `--subscriptions config/empty_subscriptions.yaml`** — 跳过订阅过滤,
  直接看所有新内容

> 真实部署时换成 `telegram` / `feishu` / `email` 即可,行为完全等价。

---

## 2. 激活方式

```bash
# 单 source + console
python -m cineradar run-once --source tmdb --notifier console --mock-data

# 全 source + console
python -m cineradar run-once --source all --notifier console --mock-data
```

不需要任何环境变量;`ConsoleNotifier.__init__` 只设个 UTF-8 reconfigure,
无凭据检查。

---

## 3. 卡片格式

`ConsoleNotifier._format_card()` 输出:

```
┌─ 🎬 新片速递 ─────────────────────
│ 标题:黑客帝国 (1999)
│ 元数据:⭐ 7.5/10 | 📅 1999-03-31 | 🆔 TMDB:603
│ 简介:一名年轻的电脑黑客发现,现实世界实际上是由一个名为矩阵的计算机系统控制的。
└────────────────────────────────
```

字段填充规则:
- 标题为空 → "(无标题)"
- year 缺失 → 不显示
- 元数据按"评分 / 上映日 / TMDB id"顺序拼,缺失的 chip 自动省略
- overview 缺失 → "(无简介)";超过 200 字符自动截断加 `...`

---

## 4. Windows 编码兼容

Windows 默认 stdout 编码是 GBK(cp936),无法编码 emoji / 区块字符。
`ConsoleNotifier.__init__` 启动时尝试
`sys.stdout.reconfigure(encoding="utf-8", errors="replace")`;
若不支持(Python < 3.7 / 已经被占用),会 swallow 异常 fallback。

> 双重保护:即使 reconfigure 失败,`print()` 自身用 `errors="replace"` 会
> 把无法编码的字符替换成 `?`,不会抛异常。

---

## 5. 错误处理

| 情形 | 行为 |
| --- | --- |
| `content.title` 为空 | 计入 `_failed`,返回 `False` |
| `print()` 抛任意异常 | `_log.error("console_send_failed", ...)`,计入 `_failed`,返回 `False` |
| stdout 写满 / 编码失败 | 同上,永不向上冒泡(被 `pipeline._safe_send` 兜底) |

CLI 层看不到任何"打印失败"的 stack trace — 失败计 `RunResult.failed`,
成功计 `RunResult.notified`。

---

## 6. 状态跟踪

`ConsoleNotifier` 内部维护:

```python
self._sent: list[int] = []                  # 成功发送的 content_id 列表
self._failed: list[tuple[int, str]] = []    # 失败的 (content_id, reason)
```

主要给单测断言用,生产代码不读这两个属性。

---

## 7. `test_send`

`ConsoleNotifier` **不**实现 `test_send` — 因为它本来就在 stdout,
跑 `test-notify --notifier console` 会打一行
`[WARN] notifier 'console' 未实现 test_send,跳过发送。` 然后退出码 0。

要"测" console 通知,直接 `run-once --notifier console --mock-data` 即可。

---

## 8. 常见用法速查

```bash
# 1. 跑 fixture 看效果
python -m cineradar run-once --source tmdb --notifier console --mock-data

# 2. 跑所有 fixture(自动跳过没 mock 的 source)
python -m cineradar run-once --source all --notifier console --mock-data

# 3. 跑真实数据 + console(看真实新片)
python -m cineradar run-once --source tmdb --notifier console
python -m cineradar run-once --source tvdb --notifier console
python -m cineradar run-once --source anilist --notifier console

# 4. CI smoke test
python -m cineradar run-once --source tmdb --notifier console --mock-data \
  && echo "OK" || echo "FAIL"
```

---

## 9. 实现细节

- 文件: `src/cineradar/notifiers/console.py`(99 行,无外部依赖)
- 测试: `tests/test_smoke.py` + 集成测试覆盖
- 注册: 模块顶层 `@register_notifier`,通过
  `cineradar.notifiers.__init__` 导入触发
- HTTP 客户端: 无
- 资源释放: `aclose()` 是 no-op(无状态)
