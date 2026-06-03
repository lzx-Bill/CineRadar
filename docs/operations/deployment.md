# 部署指南

> 推荐方案:**systemd**(Linux) / **Task Scheduler**(Windows) / **容器** / **Supervisord**

CineRadar v0.3 起提供 **两种**部署风格:

- **`run-once` 模式**(v0.2.0 起)— 外层调度器(cron / Task Scheduler /
  k8s CronJob / Nomad)周期触发 `python -m cineradar run-once ...`。
  进程冷启动 ~500ms,适合"按节奏跑一次"的场景,跟 v0.2.0 行为完全一致。
- **`serve` 模式**(v0.3 起)— 一个 Python 进程常驻,内部用
  [APScheduler](https://apscheduler.readthedocs.io/) 按 cron 节奏
  跑 :class:`ContentPipeline`。响应 SIGINT / SIGTERM 优雅退出。
  适合"24×7 监听新片"的场景,省掉外层 cron,统一一份业务代码。

两种模式走的是同一份 `ContentPipeline` 业务代码 — 只是触发方式不同,
行为完全一致(同一份 dedup / 订阅规则 / notifier 列表)。

---

## 1. 部署模式对比

| 模式 | 适合 | 复杂度 | 推荐度 |
| --- | --- | --- | --- |
| **`serve` + systemd service**(Linux) | 7×24 服务器 | 低 | ⭐⭐⭐⭐⭐ |
| **`serve` + Windows Task Scheduler 开机自启** | 个人 Windows 机器 | 低 | ⭐⭐⭐⭐ |
| **systemd timer + `run-once`**(Linux) | 已有 timer 习惯 | 低 | ⭐⭐⭐⭐ |
| **Task Scheduler + `run-once`**(Windows) | 个人 Windows 机器 | 低 | ⭐⭐⭐ |
| **cron** + `run-once` | 已有 cron 环境的 Linux | 低 | ⭐⭐⭐⭐ |
| **容器**(Docker / Compose) | 容器化平台 | 中 | ⭐⭐⭐ |
| **Supervisord** | 已有 supervisord 的环境 | 中 | ⭐⭐⭐ |
| **手动 while 循环** | 临时调试 | — | ❌(不推荐生产) |

`serve` 是 v0.3+ 的新推荐 — 一个进程跑 cron,跟外层调度器解耦。

---

## 2. systemd(推荐,Linux)

### 2.0 选择部署模式

`serve` 模式是 v0.3+ 的推荐,对应一节(2.1-2.3)的内容;
若你仍在用 `run-once` + systemd timer,跳到 [2.4](#24-systemd-timer--run-once-备选)。

### 2.1 `serve` 模式:常驻 service

#### 准备部署用户

```bash
# 创建专用用户
sudo useradd --system --shell /bin/bash --home /opt/cineradar cineradar

# 拷贝项目(避免在 /opt 跑 git pull,推荐打 tag + 拷贝)
sudo mkdir -p /opt/cineradar
sudo chown cineradar:cineradar /opt/cineradar
sudo -u cineradar bash -c "git clone <repo-url> /opt/cineradar/repo"

# 装依赖
sudo -u cineradar bash -c "cd /opt/cineradar/repo && uv sync"

# 写 .env(注意:不要 commit,权限锁紧)
sudo -u cineradar bash -c "cp .env.example /opt/cineradar/repo/.env"
sudo -u cineradar nano /opt/cineradar/repo/.env
sudo chmod 600 /opt/cineradar/repo/.env
```

#### 启用 serve 模式(config)

`config/local.yaml` 里加(或者改 `default.yaml`,但不推荐 — 用 `local.yaml` 不污染 git):

```yaml
scheduler:
  enabled: true           # 关键:把默认的 false 改成 true
  cron: "0 */2 * * *"     # 每 2 小时跑一次
  source: all             # "all" 走 config.sources 里所有 enabled 的源
  notifier: telegram      # 默认通知渠道(可逗号分隔:"telegram,feishu")
```

也可以命令行覆盖:

```bash
python -m cineradar serve --schedule '*/15 * * * *' --source tmdb --notifier telegram
# 或临时强制启动(忽略 scheduler.enabled)
python -m cineradar serve --force
```

#### Unit 文件

`/etc/systemd/system/cineradar.service`:

```ini
[Unit]
Description=CineRadar — 全球新片雷达 (serve mode)
After=network-online.target
Wants=network-online.target

[Service]
# serve 模式是常驻进程:Type=simple 即可
Type=simple
User=cineradar
Group=cineradar
WorkingDirectory=/opt/cineradar/repo
Environment="PATH=/opt/cineradar/repo/.venv/bin:/usr/bin"
EnvironmentFile=/opt/cineradar/repo/.env

# 关键:启 serve 命令(不是 run-once)
# 默认节奏 / source / notifier 走 config.scheduler.*;命令行也可以覆盖。
ExecStart=/opt/cineradar/repo/.venv/bin/python -m cineradar serve \
    --schedule "0 */2 * * *" \
    --source all \
    --notifier telegram

# 崩溃自动重启(serve 模式常驻,异常退出应该被 systemd 拉起)
Restart=on-failure
RestartSec=30s
# 启动后 10s 还活着就算 ready
TimeoutStartSec=10s
# 优雅 shutdown:收到 SIGTERM 后等 60s 还没退就强杀
# 跟 APScheduler.shutdown(wait=True) 的预期时间匹配
KillMode=mixed
KillSignal=SIGTERM
TimeoutStopSec=60s

# 安全加固
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/cineradar/repo/data /var/log/cineradar

# 日志(serve 是常驻进程,建议走 journal,不用 nohup 重定向)
StandardOutput=journal
StandardError=journal
SyslogIdentifier=cineradar
```

#### 启用 + 启动 + 查日志

```bash
sudo mkdir -p /var/log/cineradar
sudo chown cineradar:cineradar /var/log/cineradar

sudo systemctl daemon-reload
sudo systemctl enable cineradar.service    # 开机自启
sudo systemctl start cineradar.service

# 状态 + 日志
sudo systemctl status cineradar.service
sudo journalctl -u cineradar.service -f    # 实时跟踪
sudo journalctl -u cineradar.service -n 200 --no-pager

# 优雅重启(发 SIGTERM,等 60s 内自然退)
sudo systemctl reload-or-restart cineradar.service

# 立刻停(强杀)
sudo systemctl kill -s SIGTERM cineradar.service
```

#### 验证 cron 触发

APScheduler 在 5 段 cron 表达式的下一个匹配点会触发 pipeline。
最简单:把 `cron` 临时设成 `*/2 * * * *`(每 2 分钟)观察 journal:

```bash
sudo journalctl -u cineradar.service -f | grep -E "serve\.|pipeline\."
# 看到 "serve.scheduler_started" + 每 2 分钟一条 "serve.pipeline_run_done" 就 OK
```

验证完改回 `0 */2 * * *` 之类。

#### 日志

- **stdout/stderr** → 走 systemd journal(`journalctl -u cineradar.service`)
- **结构化 JSON 日志** → 把 `.env` 里的 `LOG_FORMAT=json`,
  配合 Vector / Promtail / Filebeat 集中采集

`/etc/logrotate.d/cineradar`(serve 模式常驻,主要给手动 `run-once` 用):

```
/var/log/cineradar/*.log {
    daily
    rotate 14
    compress
    delaycompress
    notifempty
    create 0640 cineradar cineradar
    sharedscripts
    postrotate
        systemctl kill -s SIGTERM cineradar.service >/dev/null 2>&1 || true
    endscript
}
```

---

### 2.4 systemd timer + `run-once`(备选)

如果你不想用 serve 模式,继续走"外层 timer + run-once"的旧部署风格,
本节是原来的内容。

#### 准备部署用户

```bash
# 创建专用用户
sudo useradd --system --shell /bin/bash --home /opt/cineradar cineradar

# 拷贝项目(避免在 /opt 跑 git pull,推荐打 tag + 拷贝)
sudo mkdir -p /opt/cineradar
sudo chown cineradar:cineradar /opt/cineradar
sudo -u cineradar bash -c "git clone <repo-url> /opt/cineradar/repo"

# 装依赖
sudo -u cineradar bash -c "cd /opt/cineradar/repo && uv sync"

# 写 .env(注意:不要 commit,权限锁紧)
sudo -u cineradar bash -c "cp .env.example /opt/cineradar/repo/.env"
sudo -u cineradar nano /opt/cineradar/repo/.env
sudo chmod 600 /opt/cineradar/repo/.env
```

#### Unit 文件

`/etc/systemd/system/cineradar.service`:

```ini
[Unit]
Description=CineRadar — 全球新片雷达
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=cineradar
Group=cineradar
WorkingDirectory=/opt/cineradar/repo
Environment="PATH=/opt/cineradar/repo/.venv/bin:/usr/bin"
EnvironmentFile=/opt/cineradar/repo/.env

# 单次跑 — 适合 timer 触发;本例按"每天 8 点 + 20 点"两次
ExecStart=/opt/cineradar/repo/.venv/bin/python -m cineradar run-once \
    --source tmdb --source tvdb --source anilist \
    --notifier telegram --notifier feishu \
    --language zh-CN \
    >> /var/log/cineradar/run.log 2>&1

# 重试 + 退出码
Restart=on-failure
RestartSec=30s
TimeoutStartSec=600s

# 安全加固
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/cineradar/repo/data /var/log/cineradar
```

`/etc/systemd/system/cineradar.timer`:

```ini
[Unit]
Description=CineRadar — 每天 8 点和 20 点跑两次

[Timer]
# 每天 08:00 和 20:00 各一次
OnCalendar=*-*-* 08:00:00
OnCalendar=*-*-* 20:00:00
# 错过执行(系统关机了)时,启动后补跑
Persistent=true

[Install]
WantedBy=timers.target
```

启用 + 启动:

```bash
sudo mkdir -p /var/log/cineradar
sudo chown cineradar:cineradar /var/log/cineradar

sudo systemctl daemon-reload
sudo systemctl enable cineradar.timer
sudo systemctl start cineradar.timer

# 状态
sudo systemctl list-timers cineradar.timer
sudo systemctl status cineradar.service

# 手动触发一次(测试)
sudo systemctl start cineradar.service
sudo journalctl -u cineradar.service -n 50
```

#### 日志

- **stdout/stderr** → 走 systemd journal,可用 `journalctl -u cineradar.service`
- **文件** → 追加到 `/var/log/cineradar/run.log`(轮转建议用 `logrotate`)
- **结构化 JSON 日志** → 把 `.env` 里的 `LOG_FORMAT=json`,
  配合 Vector / Promtail / Filebeat 集中采集

`/etc/logrotate.d/cineradar`:

```
/var/log/cineradar/*.log {
    daily
    rotate 14
    compress
    delaycompress
    notifempty
    create 0640 cineradar cineradar
    sharedscripts
    postrotate
        systemctl reload cineradar.service >/dev/null 2>&1 || true
    endscript
}
```

---

### 2.1 准备部署用户

```bash
# 创建专用用户
sudo useradd --system --shell /bin/bash --home /opt/cineradar cineradar

# 拷贝项目(避免在 /opt 跑 git pull,推荐打 tag + 拷贝)
sudo mkdir -p /opt/cineradar
sudo chown cineradar:cineradar /opt/cineradar
sudo -u cineradar bash -c "git clone <repo-url> /opt/cineradar/repo"

# 装依赖
sudo -u cineradar bash -c "cd /opt/cineradar/repo && uv sync"

# 写 .env(注意:不要 commit,权限锁紧)
sudo -u cineradar bash -c "cp .env.example /opt/cineradar/repo/.env"
sudo -u cineradar nano /opt/cineradar/repo/.env
sudo chmod 600 /opt/cineradar/repo/.env
```

### 2.2 Unit 文件

`/etc/systemd/system/cineradar.service`:

```ini
[Unit]
Description=CineRadar — 全球新片雷达
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=cineradar
Group=cineradar
WorkingDirectory=/opt/cineradar/repo
Environment="PATH=/opt/cineradar/repo/.venv/bin:/usr/bin"
EnvironmentFile=/opt/cineradar/repo/.env

# 单次跑 — 适合 timer 触发;本例按"每天 8 点 + 20 点"两次
ExecStart=/opt/cineradar/repo/.venv/bin/python -m cineradar run-once \
    --source tmdb --source tvdb --source anilist \
    --notifier telegram --notifier feishu \
    --language zh-CN \
    >> /var/log/cineradar/run.log 2>&1

# 重试 + 退出码
Restart=on-failure
RestartSec=30s
TimeoutStartSec=600s

# 安全加固
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/cineradar/repo/data /var/log/cineradar
```

`/etc/systemd/system/cineradar.timer`:

```ini
[Unit]
Description=CineRadar — 每天 8 点和 20 点跑两次

[Timer]
# 每天 08:00 和 20:00 各一次
OnCalendar=*-*-* 08:00:00
OnCalendar=*-*-* 20:00:00
# 错过执行(系统关机了)时,启动后补跑
Persistent=true

[Install]
WantedBy=timers.target
```

启用 + 启动:

```bash
sudo mkdir -p /var/log/cineradar
sudo chown cineradar:cineradar /var/log/cineradar

sudo systemctl daemon-reload
sudo systemctl enable cineradar.timer
sudo systemctl start cineradar.timer

# 状态
sudo systemctl list-timers cineradar.timer
sudo systemctl status cineradar.service

# 手动触发一次(测试)
sudo systemctl start cineradar.service
sudo journalctl -u cineradar.service -n 50
```

### 2.3 日志

- **stdout/stderr** → 走 systemd journal,可用 `journalctl -u cineradar.service`
- **文件** → 追加到 `/var/log/cineradar/run.log`(轮转建议用 `logrotate`)
- **结构化 JSON 日志** → 把 `.env` 里的 `LOG_FORMAT=json`,
  配合 Vector / Promtail / Filebeat 集中采集

`/etc/logrotate.d/cineradar`:

```
/var/log/cineradar/*.log {
    daily
    rotate 14
    compress
    delaycompress
    notifempty
    create 0640 cineradar cineradar
    sharedscripts
    postrotate
        systemctl reload cineradar.service >/dev/null 2>&1 || true
    endscript
}
```

---

## 3. cron(简单场景)

不需要 systemd 的精简部署:

```bash
# 编辑当前用户的 crontab
crontab -e

# 加一行(每 6 小时跑一次)
0 */6 * * * cd /opt/cineradar/repo && \
  /opt/cineradar/repo/.venv/bin/python -m cineradar run-once \
    --source tmdb --source tvdb --source anilist \
    --notifier telegram --notifier feishu \
    >> /var/log/cineradar/cron.log 2>&1
```

> 缺点:缺日志集中、缺失败重试、缺依赖补跑(系统关机错过窗口就丢了)。
> 复杂度高一点就用 systemd。

---

## 4. Windows Task Scheduler

### 4.0 选择部署模式

跟 Linux 一样,Windows 也支持 `serve` 模式(常驻)或 `run-once` 模式
(周期触发单次)。`serve` 模式在 Windows 上也能用,只是没有 systemd
的"自动重启 / 启动后 missed window 补跑"那套语义 — 靠 Task Scheduler
的"开机自启" + CineRadar 内部的 APScheduler 来实现。

### 4.1 `serve` 模式:开机自启 + APScheduler 跑 cron

适合个人 Windows 机器想"开机就 24×7 监听新片"的场景。

#### 4.1.1 准备包装脚本

`C:\CineRadar\serve.ps1`:

```powershell
$ErrorActionPreference = "Stop"
Set-Location "E:\AI\CineRadar"
$env:PYTHONUNBUFFERED = "1"

# serve 模式:常驻进程,响应 Ctrl+C 优雅退出
# (Task Scheduler "End task" 默认发 SIGBREAK / 关闭控制台 — CineRadar 也处理 SIGTERM)
& "E:\AI\CineRadar\.venv\Scripts\python.exe" -m cineradar serve `
    --schedule "0 */2 * * *" `
    --source all `
    --notifier telegram `
    2>&1 | Out-File -Append "E:\AI\CineRadar\data\serve.log"
```

#### 4.1.2 注册开机自启任务

**PowerShell 方式**(推荐,版本可移植):

```powershell
# 以管理员身份运行 PowerShell

$taskName = "CineRadarServe"
$action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-ExecutionPolicy Bypass -File C:\CineRadar\serve.ps1"

# 触发器:开机时启动,延迟 30s 让网络先就绪
$trigger = New-ScheduledTaskTrigger -AtStartup
$trigger.Delay = "00:00:30"

# 主体:当前用户(以你登录身份跑,可以访问 user-level 网络凭据)
$principal = New-ScheduledTaskPrincipal `
    -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive `
    -RunLevel Highest

# 设置:失败不重启(避免快速重启风暴;常驻进程崩了由 Task Scheduler 下次启动接管)
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 0)  # 0 = 不超时

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "CineRadar serve mode — 24×7 APScheduler-driven content radar"

# 立即启动(可选)
Start-ScheduledTask -TaskName $taskName
Get-ScheduledTask -TaskName $taskName | Format-List
```

**`schtasks` 方式**(传统 cmd):

```cmd
schtasks /Create ^
    /TN "CineRadarServe" ^
    /TR "powershell.exe -ExecutionPolicy Bypass -File C:\CineRadar\serve.ps1" ^
    /SC ONSTART ^
    /DELAY 0000:30 ^
    /RL HIGHEST ^
    /F
```

注:`schtasks` 不能直接设 `ExecutionTimeLimit:0`(不超时),需要通过
PowerShell `New-ScheduledTaskSettingsSet` 调。

#### 4.1.3 验证 + 管理

```powershell
# 状态
Get-ScheduledTask -TaskName "CineRadarServe"

# 启动 / 停止 / 重启
Start-ScheduledTask -TaskName "CineRadarServe"
Stop-ScheduledTask -TaskName "CineRadarServe"

# 看最近一次跑的结果
Get-ScheduledTask -TaskName "CineRadarServe" | Get-ScheduledTaskInfo

# 日志(在 PowerShell 里 tail)
Get-Content "E:\AI\CineRadar\data\serve.log" -Wait -Tail 50

# 卸载
Unregister-ScheduledTask -TaskName "CineRadarServe" -Confirm:$false
```

### 4.2 `run-once` 模式:Task Scheduler 周期触发单次(备选)

把 `run-once` 包成 `.bat` / `.ps1`,用 Task Scheduler 周期触发。

`C:\CineRadar\run.ps1`:

```powershell
$ErrorActionPreference = "Stop"
Set-Location "E:\AI\CineRadar"
& "E:\AI\CineRadar\.venv\Scripts\python.exe" -m cineradar run-once `
    --source tmdb --source tvdb --source anilist `
    --notifier telegram --notifier feishu `
    2>&1 | Out-File -Append "E:\AI\CineRadar\data\run.log"
```

Task Scheduler 配置:
- **Trigger**: Daily, repeat every 12 hours
- **Action**: `powershell.exe -ExecutionPolicy Bypass -File C:\CineRadar\run.ps1`
- **Settings**:
  - ☑ Run whether user is logged on or not
  - ☑ Run with highest privileges(若需写 `data/`)
  - ☑ If the task fails, restart every 1 minute, up to 3 times

---

## 5. 容器(Docker / Compose)

`Dockerfile`:

```dockerfile
FROM python:3.11-slim

# uv 装依赖
RUN pip install --no-cache-dir uv
WORKDIR /app

# 缓存依赖
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# 代码
COPY src/ ./src/
COPY config/ ./config/
COPY docs/ ./docs/  # 可选
COPY .env.example ./

# 数据目录(SQLite 落盘)
RUN mkdir -p /app/data
VOLUME ["/app/data"]

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    LOG_FORMAT=json

# 单次跑;entrypoint 改成 "serve" 待 Phase 3
ENTRYPOINT ["python", "-m", "cineradar"]
CMD ["run-once", "--source", "all", "--notifier", "telegram", "--notifier", "feishu"]
```

`docker-compose.yml`:

```yaml
services:
  cineradar:
    build: .
    container_name: cineradar
    restart: "no"     # run-once 模式不重启,接 cron
    env_file:
      - .env
    volumes:
      - ./data:/app/data
    # 想周期跑,用 host cron 触发 docker run:
    #   0 8,20 * * * docker compose -f /path/to/compose.yml run --rm cineradar
```

周期触发(host cron / k8s CronJob / Nomad 等):

```bash
# 每天 8 点 + 20 点跑一次(每个调用是独立容器,用完即扔)
0 8,20 * * * cd /opt/cineradar && \
  docker compose run --rm cineradar 2>&1 >> /var/log/cineradar/cron.log
```

---

## 6. Supervisord(已有 supervisord 的环境)

`/etc/supervisor/conf.d/cineradar.conf`:

```ini
[program:cineradar]
command=/opt/cineradar/repo/.venv/bin/python -m cineradar run-once
    --source tmdb --source tvdb --source anilist
    --notifier telegram --notifier feishu
directory=/opt/cineradar/repo
user=cineradar
autostart=false
autorestart=false
startretries=3
stopwaitsecs=30
stdout_logfile=/var/log/cineradar/supervisor.log
stderr_logfile=/var/log/cineradar/supervisor.err.log
environment=PATH="/opt/cineradar/repo/.venv/bin:%(ENV_PATH)s"
```

周期触发走 host cron(每 6 小时调一次 `supervisorctl start cineradar`)。
不推荐把 `serve` 跑在 supervisord 长期运行 — supervisord 不知道你
想用 cron 节奏触发,会一直认为进程"在跑"。

---

## 7. 数据库

### 7.1 SQLite(默认)

`data/cineradar.db` 落盘。**强烈建议**:
- `data/` 用 host volume 挂载(容器场景)
- 每周 `VACUUM` 一次:`sqlite3 data/cineradar.db "VACUUM;"`
- 每天备份:`cp data/cineradar.db backup/cineradar-$(date +%F).db`

### 7.2 PostgreSQL(生产推荐)

修改 `.env`:

```ini
DATABASE_URL=postgresql+asyncpg://cineradar:secret@db.internal:5432/cineradar
```

需要 `asyncpg`(`pip install asyncpg` 或加到 `pyproject.toml`)。

Alembic 自 v0.3 起接管 schema 迁移(详见
[`migrations.md`](migrations.md))。SQLite → PostgreSQL 切换流程:

1. 准备一个**空** PostgreSQL DB(不要用 sqlite 导出再导入 — 类型不完全兼容)
2. 配好 `DATABASE_URL` 指向新 DB
3. `uv run alembic upgrade head` — alembic 会从空 schema 重建所有表
4. 业务数据用 sql 导出 / 导入(后续工单)

schema 兼容 — `db_models.py` 用纯 SQLAlchemy 2.0 async + JSON 列,
两个 dialect 都支持,迁移脚本 `alembic upgrade head` 在 PostgreSQL
上等价可用。

---

## 8. 安全 checklist

- [ ] `.env` 权限 `chmod 600` 且 owner = 运行用户
- [ ] 不用 root 运行 CineRadar(用专用 `cineradar` 系统用户)
- [ ] systemd unit 加 `NoNewPrivileges` / `ProtectSystem=strict`
- [ ] 日志不要打明文 token(目前代码已遵守 — token 只从 env 读)
- [ ] SMTP 用 App Password / 授权码,**不要**用登录密码
- [ ] Telegram bot 的 Webhook 限白名单 IP(若从 server → Telegram 单向)
- [ ] 飞书 Webhook 启用签名校验(配 `FEISHU_WEBHOOK_SECRET`)
- [ ] `LOG_FORMAT=json` 让日志可被集中采集、审计

---

## 9. 监控

`run-once` 退出码:

| 退出码 | 含义 | 监控建议 |
| --- | --- | --- |
| 0 | 全部成功 | 静默 |
| 1 | 有 source / notifier / upsert 失败 | ⚠️ 告警,看 stderr |
| 2 | 配置缺失 / 未知 source | 🔴 严重,必须修 |

systemd / cron / k8s 都能基于 exit code 设告警,推荐:

```bash
# 简单粗暴的告警(在 .env 配套的 wrapper script)
EXIT=$?
if [ $EXIT -ne 0 ]; then
    curl -X POST https://your-monitoring/alerts \
         -d "text=CineRadar run-once 退出码 $EXIT,看 /var/log/cineradar/run.log"
fi
```

---

## 10. 升级流程

```bash
cd /opt/cineradar/repo
sudo -u cineradar git pull
sudo -u cineradar uv sync
sudo -u cineradar bash -c "uv run python -m cineradar --version"  # 验证新版本
sudo systemctl restart cineradar.timer  # 重启 timer,让下次触发用新代码
```

升级前先在 `data/cineradar.db` 上做一次 `cp` 备份:

```bash
sudo -u cineradar cp data/cineradar.db data/cineradar.db.bak-$(date +%F)
```

> Phase 3 v0.7.1 起,Alembic 接管 schema 迁移,新增列 / 改索引走
> `alembic revision --autogenerate` → 提交 migration 文件 → `alembic upgrade head`。
> 详细流程见 [`migrations.md`](migrations.md)。
> `cineradar init-db` 命令保留 `create_all` 兜底(首次启动 / 旧 DB 升级),内部已智能分流。
