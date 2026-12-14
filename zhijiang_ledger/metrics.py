"""站点轻量访问统计模块（独立 SQLite 文件 site_metrics.db，零锁竞争，隐私友好，对齐《枝江数据库》）.

设计原则：
  - 独立存放于 data/site_metrics.db（与 ledger.db 完全隔离，本地推送账本数据上云时绝不覆盖云端访问统计）。
  - 仅保存单向截断哈希，绝不存储访客原始 IP。
  - 按北京时间（UTC+8）切分「今日访客 / 今日访问」，自动过滤常见爬虫与探活脚本。
"""

from __future__ import annotations

import gzip
import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

_CST = timezone(timedelta(hours=8))
_BOT_UA_RE = re.compile(
    r"(?:bot|spider|crawl|slurp|curl/|wget/|python-httpx|python-requests|"
    r"headless|lighthouse|pingdom|uptimerobot|statuscake|monitor|scrapy|go-http-client|"
    r"censys|zgrab|masscan|nmap|nikto|expanse|paloalto|netcraft|ahrefs|semrush|mj12bot)",
    re.IGNORECASE,
)
_NGINX_LINE_RE = re.compile(
    r'^(?P<ip>\S+)\s+\S+\s+\S+\s+\[(?P<ts>[^\]]+)\]\s+'
    r'"(?P<method>[A-Z]+)\s+(?P<path>\S+)\s+HTTP/[^"]+"\s+'
    r'(?P<status>\d{3})\s+\S+\s+"[^"]*"\s+"(?P<ua>[^"]*)"'
)


def _today_cst() -> str:
    return datetime.now(_CST).strftime("%Y-%m-%d")


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SiteMetricsDB:
    """轻量独立访客（UV）与访问量（PV）计数器."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS daily_pv (
                    visit_date TEXT PRIMARY KEY,
                    pv INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS daily_visitors (
                    visit_date TEXT NOT NULL,
                    visitor_hash TEXT NOT NULL,
                    PRIMARY KEY (visit_date, visitor_hash)
                );
                CREATE TABLE IF NOT EXISTS all_visitors (
                    visitor_hash TEXT PRIMARY KEY,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _hash_visitor(client_ip: str, user_agent: str) -> str:
        ip = (client_ip or "unknown").strip()
        ua = (user_agent or "").strip()[:120]
        raw = f"zjledger-v1|{ip}|{ua}".encode("utf-8", errors="ignore")
        return hashlib.sha256(raw).hexdigest()[:20]

    @staticmethod
    def is_bot(user_agent: str) -> bool:
        ua = (user_agent or "").strip()
        if not ua:
            return False
        return bool(_BOT_UA_RE.search(ua))

    def _query_summary(self, conn: sqlite3.Connection, today: str) -> Dict[str, int]:
        total_uv = int(conn.execute("SELECT COUNT(*) FROM all_visitors").fetchone()[0] or 0)
        total_pv = int(conn.execute("SELECT COALESCE(SUM(pv), 0) FROM daily_pv").fetchone()[0] or 0)
        today_uv = int(
            conn.execute(
                "SELECT COUNT(*) FROM daily_visitors WHERE visit_date = ?",
                (today,),
            ).fetchone()[0]
            or 0
        )
        row_pv = conn.execute(
            "SELECT pv FROM daily_pv WHERE visit_date = ?",
            (today,),
        ).fetchone()
        today_pv = int(row_pv[0] or 0) if row_pv else 0
        return {
            "total_uv": total_uv,
            "total_pv": total_pv,
            "today_uv": today_uv,
            "today_pv": today_pv,
        }

    def get_summary(self) -> Dict[str, int]:
        today = _today_cst()
        conn = self._connect()
        try:
            return self._query_summary(conn, today)
        finally:
            conn.close()

    def record_visit(self, client_ip: str, user_agent: str) -> Dict[str, int]:
        today = _today_cst()
        conn = self._connect()
        try:
            if not self.is_bot(user_agent):
                vhash = self._hash_visitor(client_ip, user_agent)
                now = _now_utc()
                conn.execute(
                    """
                    INSERT INTO daily_pv (visit_date, pv) VALUES (?, 1)
                    ON CONFLICT(visit_date) DO UPDATE SET pv = pv + 1
                    """,
                    (today,),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO daily_visitors (visit_date, visitor_hash) VALUES (?, ?)",
                    (today, vhash),
                )
                conn.execute(
                    """
                    INSERT INTO all_visitors (visitor_hash, first_seen, last_seen)
                    VALUES (?, ?, ?)
                    ON CONFLICT(visitor_hash) DO UPDATE SET last_seen = excluded.last_seen
                    """,
                    (vhash, now, now),
                )
                conn.commit()
            return self._query_summary(conn, today)
        finally:
            conn.close()

    def import_nginx_access_logs(
        self,
        log_dir: str | Path = "/var/log/nginx",
        log_files: Optional[Iterable[str | Path]] = None,
        *,
        path_prefix: str = "/ledger",
        rebuild_visitors: bool = False,
    ) -> Dict[str, Any]:
        """幂等解析 Nginx access.log* 中的 /ledger 真实访问记录，补回上线以来的历史 UV/PV."""
        prefix = "/" + path_prefix.strip("/") if path_prefix.strip("/") else ""
        root_paths = {prefix or "/", f"{prefix}/"} if prefix else {"/"}
        api_prefix = f"{prefix}/api/v1/" if prefix else "/api/v1/"
        bootstrap_path = f"{prefix}/api/v1/bootstrap" if prefix else "/api/v1/bootstrap"
        stats_path = f"{prefix}/api/v1/stats" if prefix else "/api/v1/stats"

        files: List[Path] = []
        if log_files is not None:
            files = [Path(p) for p in log_files if Path(p).exists()]
        else:
            base = Path(log_dir)
            if base.exists():
                files = sorted(
                    p for p in base.iterdir() if p.is_file() and p.name.startswith("access.log")
                )

        js_verified_visitors: set[str] = set()
        root_events: List[Tuple[str, str, str]] = []
        track_events: List[Tuple[str, str, str]] = []
        lines_scanned = 0

        for fp in files:
            try:
                fh = (
                    gzip.open(fp, "rt", encoding="utf-8", errors="replace")
                    if fp.suffix == ".gz"
                    else fp.open("r", encoding="utf-8", errors="replace")
                )
            except OSError:
                continue
            with fh:
                for line in fh:
                    lines_scanned += 1
                    m = _NGINX_LINE_RE.match(line)
                    if not m or m.group("method") != "GET":
                        continue
                    status = int(m.group("status"))
                    if status not in (200, 304):
                        continue
                    split_url = urlsplit(m.group("path"))
                    path_only = split_url.path
                    is_api = path_only.startswith(api_prefix)
                    if path_only not in root_paths and not is_api:
                        continue
                    ua = m.group("ua")
                    if not ua or ua == "-" or self.is_bot(ua):
                        continue
                    try:
                        dt = datetime.strptime(m.group("ts"), "%d/%b/%Y:%H:%M:%S %z")
                    except ValueError:
                        continue
                    day = dt.astimezone(_CST).strftime("%Y-%m-%d")
                    ts_utc = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    vhash = self._hash_visitor(m.group("ip"), ua)

                    if is_api:
                        js_verified_visitors.add(vhash)
                    if path_only in root_paths:
                        root_events.append((day, ts_utc, vhash))
                    elif path_only in (bootstrap_path, stats_path):
                        qs = parse_qs(split_url.query, keep_blank_values=False)
                        if path_only == bootstrap_path or (qs.get("track") or [""])[0].strip().lower() in ("1", "true", "yes"):
                            track_events.append((day, ts_utc, vhash))

        daily_root_pv: Dict[str, int] = {}
        daily_track_pv: Dict[str, int] = {}
        daily_uv_sets: Dict[str, set[str]] = {}
        visitor_seen: Dict[str, Tuple[str, str]] = {}
        scanners_filtered = 0

        for day, ts_utc, vhash in root_events:
            if vhash not in js_verified_visitors:
                scanners_filtered += 1
                continue
            daily_root_pv[day] = daily_root_pv.get(day, 0) + 1
            daily_uv_sets.setdefault(day, set()).add(vhash)
            prev = visitor_seen.get(vhash)
            visitor_seen[vhash] = (ts_utc, ts_utc) if prev is None else (min(prev[0], ts_utc), max(prev[1], ts_utc))

        for day, ts_utc, vhash in track_events:
            daily_track_pv[day] = daily_track_pv.get(day, 0) + 1
            daily_uv_sets.setdefault(day, set()).add(vhash)
            prev = visitor_seen.get(vhash)
            visitor_seen[vhash] = (ts_utc, ts_utc) if prev is None else (min(prev[0], ts_utc), max(prev[1], ts_utc))

        all_days = set(daily_root_pv.keys()) | set(daily_track_pv.keys())
        daily_pv_counts = {
            day: max(daily_root_pv.get(day, 0), daily_track_pv.get(day, 0))
            for day in all_days
        }

        today = _today_cst()
        conn = self._connect()
        try:
            if rebuild_visitors:
                conn.execute("DELETE FROM daily_pv")
                conn.execute("DELETE FROM daily_visitors")
                conn.execute("DELETE FROM all_visitors")
            for day, pv in daily_pv_counts.items():
                conn.execute(
                    """
                    INSERT INTO daily_pv (visit_date, pv) VALUES (?, ?)
                    ON CONFLICT(visit_date) DO UPDATE SET pv = MAX(pv, excluded.pv)
                    """,
                    (day, pv),
                )
            for day, hashes in daily_uv_sets.items():
                conn.executemany(
                    "INSERT OR IGNORE INTO daily_visitors (visit_date, visitor_hash) VALUES (?, ?)",
                    [(day, h) for h in hashes],
                )
            conn.executemany(
                """
                INSERT INTO all_visitors (visitor_hash, first_seen, last_seen)
                VALUES (?, ?, ?)
                ON CONFLICT(visitor_hash) DO UPDATE SET
                    first_seen = MIN(first_seen, excluded.first_seen),
                    last_seen = MAX(last_seen, excluded.last_seen)
                """,
                [(h, fs, ls) for h, (fs, ls) in visitor_seen.items()],
            )
            conn.commit()
            summary = self._query_summary(conn, today)
        finally:
            conn.close()

        return {
            "files_scanned": [str(f) for f in files],
            "lines_scanned": lines_scanned,
            "hits_matched": sum(daily_pv_counts.values()),
            "scanners_filtered": scanners_filtered,
            "days_found": sorted(daily_pv_counts.keys()),
            "visitors": summary,
        }
