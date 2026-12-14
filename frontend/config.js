/**
 * 枝江记账本前端配置（前后端分离 + 同域名子路径部署，仅需改此文件）
 */
window.LEDGER_CONFIG = {
  API_BASE: "",
  STATIC_SNAPSHOT_URL: "./data/ledger_snapshot.json",
  // 关联的《枝江数据库》地址：留空时自动判断（本地 :8010 -> http://127.0.0.1:8000/，同域线上 -> /）
  CORPUS_SITE_URL: "",
  SITE_NAME: "枝江记账本",
  SITE_TAGLINE: "嘉然 · 贝拉 · 乃琳 · 向晚 · 心宜 · 思诺 全品类已记账档案馆",
  AUTHOR_NAME: "没品人类之一",
  AUTHOR_BILIBILI_URL: "https://space.bilibili.com/396896138",
  GITHUB_REPO_URL: "https://github.com/RicojrH/zhijiang-database",
};
