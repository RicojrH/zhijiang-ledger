# 枝江记账本 (Zhijiang Ledger)

[枝江字幕检索 (zhijiang-database)](https://github.com/RicojrH/zhijiang-database) 的姊妹站——面向粉丝与二创作者的主播**「已记账 / 立 Flag」与还债成果档案馆**。

- **线上访问**：`https://zjdb.mprlzy.top/ledger/`（与主站 `https://zjdb.mprlzy.top/` 同域名双向互通）
- **数据来源与声明**：账目记录来源于 **AI 自动筛查（基于 LLM，结果可能存在误报或遗漏）** 与 **人工定期巡检**；每条公开记录均附记账原因、主播原话、B 站原片精确时间戳（`BV + 分P + 秒数`）及前后字幕上下文，所有已还债记录均附核实过的 B 站投稿/回放/切片直链，欢迎结合原片自行核对与反馈纠错。
- **只读解耦**：本地挖掘与巡检仅以 SQLite `mode=ro` + `PRAGMA query_only = ON` 只读访问《枝江数据库》的 `zhijiang_subtitles.db`，绝不写入或影响主字幕库。
- **四大精简品类**：`歌曲演唱`、`舞蹈翻跳`、`直播企划`、`其它约定`，支持多人合作约定、催账时间线、还债成果档案与成员主题色还账进度条。
- **前后端分离 & 公网安全隔离**：云端挂载 `backend.app:public_app`（纯只读接口 + 限流反爬，不暴露 `/debug` 或任何管理接口）；本地挂载 `backend.app:local_app` 提供 `/debug` 一键增量更新与审校运维台。
- **纠错 / 漏记私信引导**：账目“纠错”和顶部“+ 补充漏记”只弹轻量引导并把反馈线索复制到剪贴板，再引导用户通过 B 站私信联系；不新增站内反馈表单或写入接口，并支持统一热开关。

---

## 快速开始

### 1. 本地启动
```powershell
# 默认监听 http://127.0.0.1:8010（与枝江数据库 8000 端口隔离）
python run.py serve
```
- **公开展示站**：`http://127.0.0.1:8010/`
- **本地运维与审校台**：`http://127.0.0.1:8010/debug`

### 反馈引导开关

`config/feedback.json` 中的 `enableFeedback` 与 `bilibiliUid` 可通过只读接口 `GET /api/v1/config` 实时读取，修改文件后刷新页面即可生效；`LEDGER_ENABLE_FEEDBACK` / `LEDGER_BILIBILI_UID` 可覆盖文件值。与字幕库同机部署时，可把 `LEDGER_FEEDBACK_CONFIG_PATH` 与 `ZJ_FEEDBACK_CONFIG_PATH` 指向同一份 JSON，实现两站同步关闭全部反馈入口。

### 2. 日常一键增量更新
当《枝江数据库》入库新直播后，可在 `/debug` 首页点击 **「执行一键增量更新」**，或在终端运行：
```powershell
python run.py update-all
```
流水线会自动依次执行：**增量挖掘字幕库新场次 → BV 换源与上下文补齐 → 代码自动审校与还债线索扫描 → 打包新 Gemini 批次 → 刷新前端静态快照 → 全库健康体检**。

### 3. 一键增量热同步上云（零停服）
与《枝江数据库》采用同款 **SQLite WAL 增量热同步**：比对本地与云端账本内容签名清单，仅打包传输新增/变动/删除的账目补丁（通常仅几 KB，跳过本地 40MB+ `candidates` 候选表），云端 WAL 热写入并原地刷新静态快照，**无需重启服务、秒级生效**。

支持在本地运维台 `/debug` 的 **「云端同步与发布」** 面板一键推送（支持 SSH 免密配置与实时日志），也可使用命令行脚本：
```powershell
# 增量热同步变动账目与公告（零停服、不重启云端服务）
.\scripts\sync_ledger_to_cloud.ps1
# 如同时修改了前后端代码，先 git push 后加 -IncludeCode（拉取代码 + 增量同步 + 重启服务）
.\scripts\sync_ledger_to_cloud.ps1 -IncludeCode
# 兜底全量覆盖重建 ledger.db（仅紧急重建时使用）
.\scripts\sync_ledger_to_cloud.ps1 -FullOverwrite
```
完整云端部署与同域名 `/ledger` 反代配置见 **[DEPLOY.md](DEPLOY.md)**。

---

## 目录结构

```text
zhijiang-ledger/
├── config/
│   ├── members.json                # 6 位成员应援色、别称与 4 大品类定义
│   └── feedback.json               # 纠错 / 漏记引导总开关与 B 站 UID
├── zhijiang_ledger/
│   ├── config.py                   # 路径与环境配置
│   ├── schema.sql / db.py          # 独立 SQLite (data/ledger.db) 建库、去重归并、统计与静态导出
│   ├── miner.py                    # 只读语料挖掘引擎（FTS5 召回 + 上下文窗口聚合）
│   ├── gemini_bridge.py            # Gemini 网页版批次导出 + 容错 JSON 解析入库
│   ├── matcher.py                  # 还债线索检索 + B 站 BV 元数据自动查询
│   ├── auto_reviewer.py            # 纯代码自动审校与去重引擎
│   ├── updater.py                  # 一键增量更新流水线与全库健康巡检
│   ├── live_corpus.py              # 与《枝江数据库》只读实时字幕联动层
│   ├── sync_delta.py               # 增量热同步引擎（内容签名比对 + gzip 补丁 + WAL 热写入）
│   ├── cloud_ops.py                # 本地后端一键增量热同步上云模块
│   └── cli.py                      # 统一命令行入口
├── backend/
│   ├── app.py                      # FastAPI（public_app 云端只读 / local_app 本地运维）
│   ├── anti_scrape.py              # 公网限流与防恶意爬虫中间件
│   ├── debug_console.html          # 本地后端运维台（仅本地模式挂载于 /debug）
│   └── routers/{public,admin}.py   # 公网只读 API 与本地私有管理 API
├── frontend/
│   ├── index.html / styles.css / app.js / config.js / favicon.svg
│   └── data/ledger_snapshot.json   # 公开静态快照（可纯静态降级）
├── scripts/sync_ledger_to_cloud.ps1
├── tests/test_ledger.py
└── DEPLOY.md / Gemini网页版操作指南.md
```
