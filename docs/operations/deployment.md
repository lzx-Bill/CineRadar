# 部署指南

> 推荐方案:**systemd**(Linux) / **Task Scheduler**(Windows) / **容器** / **Supervisord**

CineRadar 当前的 `serve` 命令是占位,生产部署走"外层调度器 + `run-once`"
的组合 — 把 `run-once` 放进系统级 cron / Task Scheduler / 容器编排,
按 cron 表达式周期触发即可。

---

## 1. 部署模式对比

| 模式 | 适合 | 复杂度 | 推荐度 |
| --- | --- | --- | --- |
| **systemd timer / service**(Linux) | 7×24 服务器 | 低 | ⭐⭐⭐⭐⭐ |
| **Task Scheduler**(Windows) | 个人 Windows 机器 | 低 | ⭐⭐⭐⭐ |
| **cron** + `run-once` | 已有 cron 环境的 Linux | 低 | ⭐⭐⭐⭐ |
| **容器**(Docker / Compose) | 容器化平台 | 中 | ⭐⭐⭐ |
| **Supervisord** | 已有 supervisord 的环境 | 中 | ⭐⭐⭐ |
| **手动 while 循环** | 临时调试 | — | ❌(不推荐生产) |

`serve` 命令一旦实现(`scheduler.py` 已经准备好),可省掉外层调度器;
在那之前,**推荐 systemd**。

---

## 2. systemd(推荐,Linux)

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
