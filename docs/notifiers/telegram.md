# Telegram 通知渠道

Telegram Bot 通过官方 [Bot API](https://core.telegram.org/bots/api) 推送 CineRadar
新片通知。本渠道**不依赖** `python-telegram-bot` 等重库,直接用 `httpx.AsyncClient`
调用 REST 端点,保持依赖轻量。

---

## 1. 创建 Telegram Bot

1. 在 Telegram 里搜索 **@BotFather**(蓝色勾的官方机器人)。
2. 发送 `/newbot`,按提示输入:
   - **name**:机器人显示名,如 `CineRadar Notify`
   - **username**:全局唯一的用户名,必须以 `bot` 结尾,如 `cineradar_notify_bot`
3. BotFather 返回一段长字符串 — 那就是 `bot_token`,形如:
   ```
   123456789:AAH_bxtZxKJ6fHGkRfYi5lO4qE_a3Kg9Cjs
   ```
   **不要泄漏这个 token**,它等同于机器人的密码。

### (可选)自定义命令

向 BotFather 发 `/setcommands`,粘贴:
```
new - 查看今日新片
help - 使用帮助
```
Bot 菜单会出现这两个命令。

---

## 2. 获取 chat_id

`chat_id` 是你或目标群组的唯一标识,有两种方式获取。

### 方式 A:个人用户

1. 在 Telegram 搜索 **@userinfobot**,点 **Start**。
2. 它会回复一条包含你 `Id` 的消息 — 那就是 `chat_id`(正整数)。
3. 然后**向你自己创建的 bot 也发一条消息**(随便发),让 bot 收到第一条消息。

### 方式 B:群组

1. 把你的 bot **添加到群组**。
2. 在群组里**发一条消息**(任何内容,带 `/` 开头即可,如 `/start@your_bot`)。
3. 用浏览器访问(把 `<TOKEN>` 替换为你的 bot token):
   ```
   https://api.telegram.org/bot<TOKEN>/getUpdates
   ```
4. 在返回的 JSON 里找 `"chat":{"id": -1001234567890, ...}` — 那个负数就是群组 `chat_id`(通常以 `-100` 开头)。

### 方式 C:频道

频道的 `chat_id` 是 `@channel_name` 字符串形式(需先添加 bot 为管理员),或通过
`getUpdates` 获取对应的负数 id。

---

## 3. 配置

把下面两行加到项目根目录的 `.env` 中(从 `.env.example` 复制):

```bash
# 单个 chat
TELEGRAM_BOT_TOKEN=123456789:AAH_bxtZxKJ6fHGkRfYi5lO4qE_a3Kg9Cjs
TELEGRAM_CHAT_ID=123456789

# 多个 chat(英文逗号分隔,个人 / 群组 / 频道可混用)
TELEGRAM_BOT_TOKEN=123456789:AAH_bxtZxKJ6fHGkRfYi5lO4qE_a3Kg9Cjs
TELEGRAM_CHAT_ID=123456789,-1001234567890,@my_channel
```

配置优先级:
1. 构造时传入的 `config` 字典(`bot_token` / `chat_ids` / `parse_mode`)
2. 环境变量 `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`

---

## 4. 快速验证

```bash
# 发一条测试消息(配置缺失会清晰报错)
python -m cineradar test-notify --notifier telegram
```

成功时输出:
```
[OK] 已通过 telegram 发送测试消息。
```

失败时根据情况返回不同退出码:
| 退出码 | 含义               |
| ------ | ------------------ |
| 0      | 全部 chat 发送成功 |
| 1      | 通知渠道名未知     |
| 2      | 配置缺失           |
| 3      | 运行时异常         |
| 4      | 至少一个 chat 失败 |

---

## 5. 消息格式

采用 **MarkdownV2**(Telegram 默认安全模式)。一条典型消息:

```
🎬 *新片速递*

*《黑客帝国》* \(_The Matrix_\)
⭐ 8\.7/10 | 📅 1999\-03\-31 | 🆔 603

一名年轻的电脑黑客发现,现实世界实际上是由一个名为矩阵的计算机系统控制的。

[海报](https://image.tmdb.org/t/p/w500/poster.jpg)
```

渲染效果:
- 标题加粗 `*...*`
- 原标题斜体 `_..._`(MarkdownV2 中 `_` 需转义为 `\_`,但作为斜体标记不需转义)
- 评分 / 上映日 / TMDB id 一行 meta
- 简介(超过 300 字符自动截断 + `...`)
- 海报链接 `[海报](url)`

字段为空时(meta 行、overview、poster)整行省略,不会留下多余符号。

### 自动转义

为避免 MarkdownV2 解析失败,所有用户数据(title / original_title /
overview / vote_average / release_date)中的特殊字符都会被自动转义:
``_ * [ ] ( ) ~ ` > # + - = | { } . !`` 以及反斜杠本身。

URL 在 `[label](url)` 内不会被转义,以保证链接有效。

### 长度限制

单条消息硬上限 **4096 字符**(Telegram 限制)。超出时会按 4096 截断,
末尾追加 `[truncated]` 标记。

---

## 6. 速率限制

为避免触发 Telegram 全局频率限制(~30 msg/秒),CineRadar 内部
**滑动窗口限流到 25 msg/秒**。多 chat_id 群发时,各 chat 之间会
自动间隔 ~40ms,无需业务方关心。

如需调整,改 `TelegramNotifier._rate_limiter` 的 `max_per_second`。

---

## 7. 重试策略

- **tenacity** 包装,默认 3 次
- 指数退避(1s → 2s → 4s,上限 10s)
- 触发重试的 HTTP 状态:
  - **429 Too Many Requests** — 优先遵守 `Retry-After` header
  - **5xx** 服务器错误
- 4xx(非 429)不重试 — 属于配置/参数错误,重试无意义

---

## 8. 常见错误排查

### 401 Unauthorized

```
{"ok":false,"error_code":401,"description":"Unauthorized"}
```

- `TELEGRAM_BOT_TOKEN` 错误或被重置
- 解决:向 @BotFather 发 `/token` 重新生成

### 400 Bad Request: chat not found

```
{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}
```

- `TELEGRAM_CHAT_ID` 错误
- 个人:必须先给 bot 发过至少一条消息(否则 bot 不知道这个 chat 存在)
- 群组:bot 必须已被添加到群组

### 400 Bad Request: message is too long

```
{"ok":false,"error_code":400,"description":"Bad Request: message is too long"}
```

- 通常不该出现 — 内部已自动截断到 4096
- 如频繁出现,检查模板,避免 title / overview 异常长

### 429 Too Many Requests

- 触发 Telegram 全局频率限制
- 内部已自动重试 + 遵守 Retry-After
- 若频繁出现:调低 `TelegramNotifier._rate_limiter` 的上限

### 配置缺失

CLI 输出:
```
[ERROR] 配置缺失:Telegram bot_token 未配置:...
  提示:请在 .env 中设置对应环境变量(参考 .env.example)。
```

退出码 2。检查 `.env` 是否存在、是否在项目根目录、变量名是否拼写正确。

---

## 9. 安全提醒

- **不要**把 `.env` 提交到 git(已在 `.gitignore`)
- **不要**把 bot token 贴在 issue / 聊天记录里 — 任何拿到 token 的人
  都可以用你的 bot 身份发消息
- 怀疑泄漏时,向 @BotFather 发 `/revoke` 立即吊销并重新生成

---

## 10. 实现细节

- 文件: `src/cineradar/notifiers/telegram.py`
- 测试: `tests/test_notifier_telegram.py`(36 用例,respx 拦截 httpx)
- 注册: 模块顶层 `@register_notifier`,通过 `cineradar.notifiers.__init__`
  导入触发
- HTTP 客户端: `httpx.AsyncClient`,懒加载,可通过 `await notifier.aclose()`
  关闭
- Markdown 转义函数: `_escape_markdownv2`(公开,可复用)
