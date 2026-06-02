# 飞书(Lark)通知渠道

飞书自定义机器人通过 [Incoming Webhook](https://open.feishu.cn/document/client-docs/bot-v3/use-custom-bots-in-feishu) 推送 CineRadar
新片通知。本渠道**不依赖**第三方 SDK,直接用 `httpx.AsyncClient` 调用 REST 端点,保持依赖轻量。

---

## 1. 创建飞书自定义机器人

1. 在飞书里打开**目标群聊**(机器人必须挂在群里 — 暂不支持个人单聊)
2. 群右上角 **设置** → **群机器人** → **添加机器人** → **自定义机器人**
3. 填写:
   - **机器人名字**:在群里显示的名字,如 `CineRadar Notify`
   - **描述**:可选
4. 飞书返回一段长字符串 URL — 那就是 Webhook 地址,形如:
   ```
   https://open.feishu.cn/open-apis/bot/v2/hook/<token>
   ```
   - `<token>` 是 32 位左右的不透明字符串
   - **不要泄漏这个 URL**,任何拿到 URL 的人都可以以你的机器人身份往群里发消息

### (可选)开启签名校验

签名校验可以防止别人伪造机器人消息。**强烈建议在公网/多人环境开启**。

1. 在自定义机器人的"安全设置"里,勾选**签名校验**
2. 飞书给出一段密钥(secret) — 一串字符,如 `abcd1234efgh5678`
3. 把这个密钥填到 `FEISHU_WEBHOOK_SECRET` 环境变量

开启签名校验后,飞书会拒绝所有缺 `timestamp` / `sign` 或签名错误的请求(返回 400)。

---

## 2. 配置

把下面两行加到项目根目录的 `.env` 中(从 `.env.example` 复制):

```bash
# 单个 Webhook
FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/xxxx
FEISHU_WEBHOOK_SECRET=可选_签名校验密钥

# 多个 Webhook(英文逗号分隔,可同时推送到多个群)
FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/aaaa,https://open.feishu.cn/open-apis/bot/v2/hook/bbbb
```

配置优先级:
1. 构造时传入的 `config` 字典(`webhook_urls` / `secret` / `timeout` / `interval_seconds`)
2. 环境变量 `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET`

---

## 3. 快速验证

```bash
# 发一条测试卡片消息(配置缺失会清晰报错)
python -m cineradar test-notify --notifier feishu
```

成功时输出:
```
[OK] 已通过 feishu 发送测试消息。
```

失败时根据情况返回不同退出码:
| 退出码 | 含义               |
| ------ | ------------------ |
| 0      | 全部 Webhook 成功  |
| 1      | 通知渠道名未知     |
| 2      | 配置缺失           |
| 3      | 运行时异常         |
| 4      | 至少一个 Webhook 失败 |

---

## 4. 消息格式 — 交互式卡片

采用飞书**交互式卡片**(`msg_type=interactive`)。一条典型卡片:

```
┌─────────────────────────────────────────────┐
│  🎬 新片速递                                 │
├─────────────────────────────────────────────┤
│  **《黑客帝国》 (1999)**                     │
│  *The Matrix*                               │
│                                             │
│  ⭐ 评分: 8.7/10     📅 上映: 1999-03-31     │
│  🆔 TMDB: 603                               │
│                                             │
│  一名年轻的电脑黑客发现,现实世界实际上是由  │
│  一个名为矩阵的计算机系统控制的。             │
│                                             │
│  [ 🎬 查看海报 ]  ← primary button          │
└─────────────────────────────────────────────┘
```

### 卡片结构(POST body)

```json
{
  "timestamp": "1700000000",
  "sign": "base64_encoded_hmac_sha256",
  "msg_type": "interactive",
  "card": {
    "header": {
      "title": {
        "tag": "plain_text",
        "content": "🎬 新片速递"
      }
    },
    "elements": [
      {
        "tag": "div",
        "fields": [
          {
            "is_short": false,
            "text": {
              "tag": "lark_md",
              "content": "**《黑客帝国》 (1999)**"
            }
          },
          {
            "is_short": true,
            "text": {
              "tag": "lark_md",
              "content": "⭐ **评分**: **8.7**/10"
            }
          },
          ...
        ]
      },
      {
        "tag": "div",
        "text": {
          "tag": "lark_md",
          "content": "一名年轻的电脑黑客..."
        }
      },
      {
        "tag": "action",
        "actions": [
          {
            "tag": "button",
            "text": {"tag": "plain_text", "content": "🎬 查看海报"},
            "type": "primary",
            "url": "https://image.tmdb.org/..."
          }
        ]
      }
    ]
  }
}
```

### 字段说明

- `header.title` — 固定 `🎬 新片速递`(plain_text,不解析 markdown)
- 字段网格(`div.fields`):
  - 第一行:**主标题**(`is_short: false` 独占一行)
  - 第二行(若 `original_title`):**原标题**(斜体)
  - 后续:**评分 / 上映日 / TMDB id** 短字段(`is_short: true` 两两成行)
- 简介(`div.text`,lark_md)— 超过 300 字符自动截断 + `...`
- 海报按钮(`action.actions[button]`)— 仅在 `poster_url` 非空时存在

### 字段为空时的处理

- 全部 `original_title` / `overview` / `poster_url` / `vote_average` / `release_date` / `tmdb_id` 都可以缺失
- 缺失字段不渲染对应行,卡片不会留空行/分隔符
- 简介缺失时,整段 `div.text` 不生成;海报缺失时,`action` 不生成
- `title` 为空时 `_format_card` 仍会兜底成 `(无标题)`,避免卡片渲染失败

### 渲染效果

- `lark_md` 标签里 `**...**` 渲染为加粗,`*...*` 为斜体
- `is_short: true` 的字段会左右并排展示(`is_short: false` 独占一行)
- 海报按钮在群里点击会在浏览器打开海报大图

---

## 5. 签名校验(secret 模式)

如果配置了 `FEISHU_WEBHOOK_SECRET`,每次请求会自动在 body 里加 `timestamp` 和 `sign`:

```python
import time, hmac, hashlib, base64

ts = int(time.time())
string_to_sign = f"{ts}\n{secret}"
hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).hexdigest()
sign = base64.b64encode(hmac_code.encode("utf-8")).decode("utf-8")

payload = {
    "timestamp": str(ts),
    "sign": sign,
    "msg_type": "interactive",
    "card": {...}
}
```

算法说明:
1. `string_to_sign = "{timestamp}\n{secret}"`(注意是 `\n` 换行)
2. `hmac_code = HMAC-SHA256(string_to_sign).hexdigest()`(32 字节的 hex 字符串)
3. `sign = base64(hmac_code)`(编码 hex 字符串本身,不是编码 HMAC 字节)

参考:[飞书官方文档 - 签名校验](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot#5a0e0d78)

未配置 `FEISHU_WEBHOOK_SECRET` 时,body 里不会有 `timestamp` / `sign` 字段 — 飞书照样接受(只要"安全设置"里没勾"签名校验")。

---

## 6. 速率限制

飞书官方公开的机器人 Webhook 限流是 **5 req/秒**。CineRadar 内部:

- 全局滑动窗口限流 5 req/秒(所有 Notifier 实例共享)
- 多 Webhook 同步推送时,每个 Webhook 之间**强制 200ms 间隔**(凑出 5 req/秒)
- 可以通过 `FeishuNotifier({"interval_seconds": 0})` 关闭强制间隔(不推荐)

如需调整,改 `FeishuNotifier._rate_limiter` 的 `max_per_second` 常量。

---

## 7. 重试策略

- **tenacity** 包装,默认 3 次
- 指数退避(1s → 2s → 4s,上限 10s)
- 触发重试的 HTTP 状态:
  - **429 Too Many Requests** — 优先遵守 `Retry-After` header
  - **5xx** 服务器错误
- 4xx(非 429)不重试 — 属于配置/参数错误(如 URL 错、签名错),重试无意义
- 飞书业务错误(`StatusCode != 0`)也走 NotifierError → 内部吞掉 → send 返回 `False`
- 重试用尽后内部一律返回 `False`,**不抛异常**,由 `ContentNotified` 表记录失败

---

## 8. 常见错误排查

### 飞书业务错误 `StatusCode: 1, msg: param invalid`

- 卡片 JSON 结构不合法(比如必填字段缺失)
- 解决:在飞书 [消息卡片搭建工具](https://open.feishu.cn/tool/card-builder) 验证模板
- 通常是新版飞书 schema 改动导致,可以先关掉 `FEISHU_WEBHOOK_SECRET` 复测

### HTTP 401 / 签名错误

```
{"StatusCode": 1, "msg": "sign match fail or timestamp is not within 5 minutes"}
```

- `FEISHU_WEBHOOK_SECRET` 配错(和飞书后台给的不一致)
- 或者机器**人时钟**和飞书服务器差超过 5 分钟(签名 timestamp 漂移)
- 解决:核对 secret;检查系统时间;运行 `ntpdate` / `w32tm /resync`

### HTTP 400 Bad Request

- Webhook URL 失效(机器人被删除)
- 解决:在群机器人列表里确认机器人还在,重新拷贝 URL

### HTTP 429 Too Many Requests

- 触发飞书频率限制
- 内部已自动重试 + 遵守 Retry-After
- 若频繁出现:调低 `FeishuNotifier._rate_limiter` 的上限

### Webhook URL 配置缺失

CLI 输出:
```
[ERROR] 配置缺失:飞书 webhook URL 未配置:请设置 FEISHU_WEBHOOK_URL ...
  提示:请在 .env 中设置对应环境变量(参考 .env.example)。
```

退出码 2。检查 `.env` 是否存在、是否在项目根目录、变量名是否拼写正确。

---

## 9. 安全提醒

- **不要**把 `.env` 提交到 git(已在 `.gitignore`)
- **不要**把 Webhook URL 贴在 issue / 聊天记录里 — 任何拿到 URL 的人
  都可以用你的机器人身份往群里发消息
- 怀疑泄漏时,在群里**移除**该机器人(Webhook 立即失效,新发一个会拿到新 URL)
- 强烈建议开启**签名校验**,开启后即使 URL 泄漏,攻击者没有 secret 也无法发消息

---

## 10. 实现细节

- 文件: `src/cineradar/notifiers/feishu.py`
- 测试: `tests/test_notifier_feishu.py`(51 用例,respx 拦截 httpx)
- 注册: 模块顶层 `@register_notifier`,通过 `cineradar.notifiers.__init__`
  导入触发
- HTTP 客户端: `httpx.AsyncClient`,懒加载,可通过 `await notifier.aclose()`
  关闭
- 签名函数: `_compute_sign(secret, timestamp)`(公开,可复用)
- 速率限制器: `_SlidingWindowLimiter`(单进程全局共享)
- 日志脱敏: `_redact_webhook(url)` 在日志中把 Webhook token 替换为 `***`
