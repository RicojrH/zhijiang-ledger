# 枝江记账本 · 同域名云端部署指南（与《枝江数据库》合署）

本项目与《枝江数据库》采用**完全一致的前后端分离架构**（`backend.app:public_app` 云端纯只读 + 反爬限流、`frontend/` 零构建纯静态前端），并原生支持与《枝江数据库》**部署在同一个域名下**：

- **《枝江数据库》**：`https://zjdb.mprlzy.top/`（后端监听 `127.0.0.1:8000`）
- **《枝江记账本》**：`https://zjdb.mprlzy.top/ledger/`（后端监听 `127.0.0.1:8010`）

两个项目在代码、数据库与进程上完全独立，通过顶栏双向入口无缝跳转，且共享 `localStorage.zj_theme` 浅色/深色主题设置！

---

## 一、服务器部署《枝江记账本》只读服务

### 1. 上传代码与创建虚拟环境
```bash
mkdir -p /opt/zhijiang-ledger
# 上传本项目源码（不含 data/ledger.db，数据库单独同步）
cd /opt/zhijiang-ledger
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. 配置 systemd 常驻只读服务（端口 8010）
创建 `/etc/systemd/system/zhijiang-ledger.service`：

```ini
[Unit]
Description=Zhijiang Ledger Public Read-Only API & Frontend
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/zhijiang-ledger
Environment="LEDGER_ENABLE_ADMIN=0"
Environment="LEDGER_SERVE_FRONTEND=1"
Environment="LEDGER_ANTI_SCRAPE=1"
Environment="LEDGER_DB_PATH=/opt/zhijiang-ledger/data/ledger.db"
Environment="LEDGER_CORPUS_DB_PATH=/opt/zhijiang/data/zhijiang_subtitles.db"
Environment="LEDGER_CORPUS_SITE_URL=/"
Environment="LEDGER_FEEDBACK_CONFIG_PATH=/opt/zhijiang/config/feedback.json"
Environment="LEDGER_CORS_ORIGINS=https://zjdb.mprlzy.top"
ExecStart=/opt/zhijiang-ledger/.venv/bin/uvicorn backend.app:public_app --host 127.0.0.1 --port 8010 --workers 2
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

> **说明**：云端只挂 `public_app`，不加载 `/admin`、`/debug`、`/api/v1/admin/*` 与 `/docs`，且默认开启公网限流与恶意爬虫拦截。

启动服务：
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now zhijiang-ledger
sudo systemctl status zhijiang-ledger
```

---

## 二、同一域名反向代理配置（Caddy / Nginx 任选其一）

### 方案 A：Caddy（推荐，最简洁）
编辑 `/etc/caddy/Caddyfile`：

```caddy
zjdb.mprlzy.top {
    encode zstd gzip

    # 访问 /ledger 自动补尾斜杠到 /ledger/，保证相对路径解析一致
    redir /ledger /ledger/ 308

    # 枝江记账本（自动剥离 /ledger 前缀后反代给 8010）
    handle_path /ledger/* {
        reverse_proxy 127.0.0.1:8010
    }

    # 枝江数据库（主站，保持原有 8000 不变）
    handle {
        reverse_proxy 127.0.0.1:8000
    }
}
```
重载生效：`sudo systemctl reload caddy`

### 方案 B：Nginx（含前后端完全分离托管静态文件）
```nginx
server {
    listen 443 ssl http2;
    server_name zjdb.mprlzy.top;

    # 1. /ledger 自动补尾斜杠
    location = /ledger {
        return 301 /ledger/;
    }

    # 2. 枝江记账本只读 API（/ledger/api/v1/* -> 127.0.0.1:8010/api/v1/*）
    location ^~ /ledger/api/ {
        proxy_pass http://127.0.0.1:8010/api/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # 3. 枝江记账本纯静态前端（彻底前后端分离，不经过 Python）
    location ^~ /ledger/ {
        alias /opt/zhijiang-ledger/frontend/;
        index index.html;
        try_files $uri $uri/ =404;
        # 禁止公网访问本地审校页脚本
        location ~* ^/ledger/admin\.(html|js|css)$ { return 404; }
    }

    # 4. 原有《枝江数据库》配置保持不变
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

---

## 三、本地更新后一键增量热同步上云（零停服）

与《枝江数据库》采用同款 **SQLite WAL 增量热同步** 机制：通过 `sync-manifest` / `export-delta` / `apply-delta` 仅传输有新增、修改或删除的账目补丁（通常仅几 KB，不传输本地 `candidates` 挖掘表），在云端 WAL 模式下热写入并自动刷新 `frontend/data/ledger_snapshot.json`，**无需重启服务、秒级生效**：

```powershell
# 默认增量热同步（零停服）
.\scripts\sync_ledger_to_cloud.ps1
# 如需同步新代码，先 git push 再加 -IncludeCode
.\scripts\sync_ledger_to_cloud.ps1 -IncludeCode
# 如需兜底全量覆盖整库
.\scripts\sync_ledger_to_cloud.ps1 -FullOverwrite
```

---

## 四、进阶：前后端分域部署（Cloudflare Pages + 云主机 API）
与《枝江数据库》完全一致：
1. 若前端部署到 Cloudflare Pages，只需修改 `frontend/config.js` 的 `API_BASE`（如 `"https://zjdb.mprlzy.top/ledger"`）和 `CORPUS_SITE_URL`（如 `"https://zjdb.mprlzy.top/"`）；
2. 云端把 `LEDGER_SERVE_FRONTEND=0`、`LEDGER_CORS_ORIGINS=https://你的前端域名` 即可。
