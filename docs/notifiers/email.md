# 邮件(SMTP)通知渠道

CineRadar 通过 [aiosmtplib](https://aiosmtplib.readthedocs.io/) 异步 SMTP 发送 HTML +
纯文本 multipart 邮件到配置的收件人列表。支持 **STARTTLS** (587)、**SSL/TLS** (465)、
**明文** (25/2525) 三种连接模式,根据端口自动选择。

---

## 1. 工作原理

1. **配置读取** — 从 `.env` 中的 `SMTP_*` 变量构造 `EmailNotifier` 实例。
2. **模板渲染** — 单条 :class:`Content` 渲染成 **HTML 卡片 + 纯文本 fallback**
   (multipart/alternative,RFC 2046)。老式邮件客户端(纯文本 Only)也能看。
3. **TLS 自适应**:
   | 端口 | 模式            | 用途                          |
   | ---- | --------------- | ----------------------------- |
   | 465  | `use_tls=True`  | SMTPS,一次性 SSL 握手         |
   | 587  | `start_tls=True`| submission(推荐,业界标准)    |
   | 25   | 明文            | 企业内网 / 自建中继            |
   | 2525 | 明文            | 阿里云 SES / 部分云厂商       |
4. **认证** — 若 `SMTP_USERNAME` / `SMTP_PASSWORD` 已配置,自动走 AUTH LOGIN/PLAIN。
5. **重试** — 网络层异常(超时/连接失败)用 tenacity 重试 3 次,指数退避(1s/2s/4s)。
   SMTP 协议错误(如认证失败)不重试。

---

## 2. 快速配置

在项目根目录 `.env` 中填入:

```bash
# 必填
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_FROM=CineRadar <cineradar@gmail.com>
SMTP_TO=you@example.com,friend@example.com

# 可选(无认证 SMTP 不填,例如本地 relay)
SMTP_USERNAME=cineradar@gmail.com
SMTP_PASSWORD=app-password-xxxx
```

**注意**:`SMTP_TO` 用 **英文逗号** 分隔多个收件人,自动 strip 空白 / 去重。

### 2.1 Gmail(推荐配置)

Gmail **禁止**普通密码登录第三方客户端,必须用 **App Password**:

1. 开启两步验证: <https://myaccount.google.com/security>
2. 生成 App Password: <https://myaccount.google.com/apppasswords>
   - 应用选 **Mail**,设备选 **Other (CineRadar)**
   - Google 显示 16 位字符,把它填到 `SMTP_PASSWORD`
3. `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587`

### 2.2 QQ 邮箱

1. 登录 QQ 邮箱网页版 → **设置 → 账户 → POP3/IMAP/SMTP/Exchange/CardDAV/CalDAV服务**
2. 开启 **SMTP 服务**,通过短信验证
3. 点 **生成授权码**,把 16 位授权码填到 `SMTP_PASSWORD`
4. `SMTP_HOST=smtp.qq.com`, `SMTP_PORT=587`
5. `SMTP_FROM` 必须是你的 QQ 邮箱(否则会被 QQ 拒绝)

### 2.3 网易 163 / 126

1. 登录网页版 → **设置 → POP3/SMTP/IMAP**
2. 开启 SMTP 服务 + 设置授权码(不是登录密码)
3. `SMTP_HOST=smtp.163.com`(126 用 `smtp.126.com`)
4. `SMTP_PORT=465` 或 `587` 均可
5. `SMTP_FROM` 必须是你的 163 邮箱地址

### 2.4 企业邮箱 / 自建中继

```bash
SMTP_HOST=smtp.corp.example.com
SMTP_PORT=25              # 多数企业内网无加密
SMTP_FROM=cineradar@corp.example.com
SMTP_TO=team@corp.example.com
# 内网无认证时 USERNAME/PASSWORD 留空
```

### 2.5 Gmail SSL(端口 465)

```bash
SMTP_HOST=smtp.gmail.com
SMTP_PORT=465             # 自动切换到 SSL(use_tls=True)
SMTP_USERNAME=cineradar@gmail.com
SMTP_PASSWORD=app-password-xxxx
SMTP_FROM=CineRadar <cineradar@gmail.com>
SMTP_TO=you@example.com
```

### 2.6 Outlook / Office 365

```bash
SMTP_HOST=smtp.office365.com
SMTP_PORT=587
SMTP_USERNAME=you@outlook.com
SMTP_PASSWORD=your-password  # 或应用密码(若开启 2FA)
SMTP_FROM=you@outlook.com
SMTP_TO=you@example.com
```

### 2.7 阿里云 / 腾讯云 SES

```bash
# 阿里云 SES
SMTP_HOST=smtpdm.aliyun.com
SMTP_PORT=465
SMTP_USERNAME=发信地址@your-domain.com
SMTP_PASSWORD=SMTP 密码
SMTP_FROM=CineRadar <发信地址@your-domain.com>
SMTP_TO=you@example.com
```

---

## 3. 快速验证

```bash
# 1) 列出所有可用渠道(应含 email)
python -m cineradar list-notifiers

# 2) 发一封测试邮件
python -m cineradar test-notify --notifier email
```

成功时输出:

```
[OK] 已通过 email 发送测试消息。
```

退出码:

| 退出码 | 含义                    |
| ------ | ----------------------- |
| 0      | 发送成功                |
| 1      | 通知渠道名未知          |
| 2      | 配置缺失(必填字段未填) |
| 3      | 运行时异常              |
| 4      | 发送失败(SMTP 服务器拒) |

---

## 4. 邮件内容模板

一封典型的 CineRadar 邮件长这样(HTML 渲染,邮件客户端通用):

- **顶部**: 🎬 CINE RADAR · 新片速递 标签
- **主卡片**(600px 宽,白底圆角):
  - **左侧**: 海报缩略图(140px,可选)
  - **右侧**:
    - 标题(20px 粗体)+ 年份
    - 评分 chip(⭐ 8.7/10) / 上映日 / 类型 / TMDB id 等
    - 简介(超过 600 字符自动截断)
    - 蓝色 **"查看原片 →"** 按钮(链接到 TMDB / IMDb / AniList)
- **底部**: 分隔线 + "由 CineRadar 自动推送" 小字

**纯文本 fallback**(老式客户端 / 邮件列表归档):

```
🎬 新片速递 — 黑客帝国 (1999)
========================================

评分: 8.7/10 / 上映日期: 1999-03-31 / 类型: 电影 / TMDB ID: 603

简介:
一名年轻的电脑黑客发现,现实世界实际上是由一个名为矩阵的
计算机系统控制的。

海报: https://image.tmdb.org/t/p/w500/poster.jpg

查看原片: https://www.themoviedb.org/movie/603
```

### 4.1 主题格式

```
🎬 新片速递 - {title} ({year})
```

- `title` 是 `Content.title`(中文名优先,英文名次之)
- `year` 缺失时省略括号
- 含中文 / emoji,自动用 RFC 2047 base64 编码主题行

### 4.2 "查看原片" 链接选择

按以下优先级挑第一个非空的:

| Content 字段        | 链接                                                  |
| ------------------- | ----------------------------------------------------- |
| `tmdb_id`           | `https://www.themoviedb.org/{movie\|tv}/{tmdb_id}`    |
| `imdb_id`           | `https://www.imdb.com/title/{imdb_id}/`               |
| `tvdb_id`           | `https://thetvdb.com/search?query={title}`            |
| `anilist_id`        | `https://anilist.co/anime/{anilist_id}`               |
| 全空                | 不显示按钮                                            |

---

## 5. 配置优先级

按以下顺序合并(高优先级覆盖低优先级):

1. 构造时传入的 `config` 字典:
   ```python
   from cineradar.notifiers.email import EmailNotifier
   n = EmailNotifier({
       "host": "smtp.gmail.com",
       "port": 587,
       "username": "...",
       "password": "...",
       "from_addr": "CineRadar <...>",
       "to_addrs": ["a@x.com", "b@x.com"],
   })
   ```
2. 环境变量 `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` /
   `SMTP_FROM` / `SMTP_TO`

---

## 6. 速率与重试

- **重试次数**: 3 次(tenacity,指数退避 1s/2s/4s,上限 10s)
- **可重试异常**: `aiosmtplib.SMTPException` / `ConnectionError` / `TimeoutError` / `OSError`
- **不可重试**: `SMTPResponseException`(535 认证失败、503 命令错误等)
  — 这类错误属于配置/账号问题,重试无意义,直接返回 `False`
- **超时**: 默认 30 秒/连接

### 6.1 `SMTPResponseException` **不**重试 — 为什么这条很重要

`aiosmtplib.SMTPResponseException` 是 `SMTPException` 的**子类**,
用于表示"SMTP 服务器明确拒绝"(认证失败 535、命令错误 503、收件人地址
被拒 550 等)。它**不是**网络/传输层异常,重试不会改变结果 — 反而会
在日志里堆 3 行同样错误、占用 SMTP 配额、可能触发 IP 封禁。

本渠道的 retry 谓词显式排除了它:

```python
# src/cineradar/notifiers/email.py:_is_retryable
def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, aiosmtplib.SMTPResponseException):
        # SMTP 服务器明确拒绝(认证失败、命令错误等) — 不重试
        return False
    return isinstance(
        exc, (aiosmtplib.SMTPException, ConnectionError, TimeoutError, OSError)
    )
```

> ⚠️ **不能用 `retry_if_exception_type(SMTPException)`** — 子类会被父类匹配,
> 三个 `SMTPResponseException` 会让 aiosmtplib 重试 3 次毫无意义。
> 本实现**必须**用 `retry_if_exception` + 自定义谓词。

可重试的典型情形:

| 异常 | 含义 | 行为 |
| --- | --- | --- |
| `aiosmtplib.SMTPConnectTimeoutError` | TCP 连接超时 | 重试 |
| `aiosmtplib.SMTPConnectError` | 连接被拒(RST) | 重试 |
| `ConnectionResetError` / `OSError` | 套接字层异常 | 重试 |
| `asyncio.TimeoutError` | 整体 aiosmtplib 超时 | 重试 |

不可重试的典型情形:

| 异常 | 典型 code | 含义 | 行为 |
| --- | --- | --- | --- |
| `SMTPResponseException(535, ...)` | 535 | 认证失败(账号 / 授权码错) | 立即 False,日志记录 code + message |
| `SMTPResponseException(550, ...)` | 550 | 收件人被拒 / 拒中转 | 立即 False |
| `SMTPResponseException(503, ...)` | 503 | 命令顺序错(STARTTLS 后忘了 AUTH) | 立即 False |
| `SMTPResponseException(421, ...)` | 421 | 服务端临时拒连 / 限流 | 立即 False |

> 注:421 表面像"临时问题",但 SMTP 协议规定 421 含义是"关闭传输通道,
> 请稍后重试" — 是连接级关闭,本渠道按 SMTP 协议约定不重试,
> 留给外部调度器 / 下次 `run-once` 重试。

---

## 7. 常见错误排查

### 7.1 `535 Authentication credentials invalid`

- `SMTP_USERNAME` / `SMTP_PASSWORD` 错
- Gmail / QQ / 163 邮箱**必须**用授权码 / App Password,**不是**登录密码
- 解决:按上面 2.1-2.3 节重新生成授权码

### 7.2 `530 5.7.0 Authentication Required`(Gmail)

- 用了登录密码而非 App Password
- 或者 App Password 输入时多了空格(Gmail 16 位有 4 个空格分组)
- 解决:重新生成 + **去掉所有空格**

### 7.3 `550 5.7.1 Relaying denied`

- `SMTP_FROM` 不在 SMTP 服务器允许的发件列表里
- Gmail 场景: `SMTP_FROM` 必须等于 `SMTP_USERNAME`
- 解决:把 `SMTP_FROM` 改成账号邮箱地址(可以带 `Name <addr>` 格式)

### 7.4 `421 4.7.0 Try again later, closing connection`

- SMTP 服务器端临时拒连(可能 IP 进了黑名单)
- 内部会自动重试 3 次
- 若持续:换端口 / 走代理 / 换服务商

### 7.5 `SSL: CERTIFICATE_VERIFY_FAILED`

- 客户端 SSL 证书校验失败(企业内网 / 自签名证书常见)
- 当前未提供 `validate_certs=False` 选项;若你**确认**证书可信,可临时把
  `SMTP_PORT` 改成 587 走 STARTTLS(明文升级,服务端证书仍会校验)
- 或在 `_send_once` 内手动构造 `ssl.SSLContext` 注入

### 7.6 配置缺失

CLI 输出:
```
[ERROR] 配置缺失:SMTP_HOST 未配置:请在 .env 中设置 SMTP_HOST(例如 smtp.gmail.com)
  提示:请在 .env 中设置对应环境变量(参考 .env.example)。
```

退出码 2。检查 `.env` 是否在项目根目录 / 变量名是否拼写正确。

### 7.7 邮件被扔到垃圾箱

- **没设 SPF / DKIM**:发送域名没配 SPF 记录,反垃圾系统会扣分
  - 解决方法:在域名 DNS 加 `v=spf1 include:_spf.google.com ~all`(Gmail)
  - 或 `v=spf1 include:spf.mail.qq.com ~all`(QQ)
- **HTML 含被屏蔽的关键词 / 链接**:极少见,若有把 `<a>` 链接换纯文本
- **IP 信誉低**:自建 SMTP 易中招,推荐 Gmail / QQ / 163

---

## 8. 进阶:多发件人(轮询)

如果想把"高频电影"和"低频动漫"分开发,避免淹没收件箱,可创建两个 `EmailNotifier`
实例,通过 `SubscriptionEngine` 的 `notifiers` 字段绑定不同的规则集:

```python
# 在订阅规则里指定 notifier 名字
{
  "name": "movies-only",
  "type_filter": ["movie"],
  "notifiers": ["email-movies"]
},
{
  "name": "anime-only",
  "type_filter": ["anime"],
  "notifiers": ["email-anime"]
}
```

`email-movies` / `email-anime` 是**同一个 notifier name**(都是 `"email"`),
未来 Phase 3 可以扩展为按 `name` 后缀区分。

---

## 9. 安全提醒

- **不要**把 `.env` 提交到 git(已在 `.gitignore`)
- **不要**把授权码 / 密码贴在 issue / 聊天记录里
- 怀疑邮箱授权码泄漏:**立即**到邮箱设置里**撤销授权码** / **修改密码**
- Gmail 场景:删除 App Password 路径: <https://myaccount.google.com/apppasswords>

---

## 10. 实现细节

- **文件**: `src/cineradar/notifiers/email.py`(~580 行)
- **测试**: `tests/test_notifier_email.py`(85 用例,`unittest.mock` 拦截
  `aiosmtplib.SMTP` — 不真发邮件)
- **依赖**: `aiosmtplib>=3.0`(已在 `pyproject.toml` 的 `dependencies` 中)
- **注册**: 模块顶层 `@register_notifier`,通过 `cineradar.notifiers.__init__`
  导入触发
- **连接方式**: `aiosmtplib.SMTP(...)` async context manager
- **重试库**: `tenacity.AsyncRetrying`(不抛 `RetryError`,内部转成具体异常)
- **HTML 转义**: `html.escape`(防 XSS / 模板注入)
- **HTML 渲染**: 内联 CSS + `<table>` 布局(避免 Gmail/Outlook 剥外链)
- **Date header**: `email.utils.formatdate` 风格的本地时间
- **Auto-Submitted header**: `auto-generated`(Outlook 降低垃圾评分)
