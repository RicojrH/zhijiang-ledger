"""本地运维后台的一键云端同步模块（仅在本地管理模式启用，公网只读模式永不挂载）.

安全设计：
  - 服务器地址配置保存在本地 .cloud_sync.env（已在 .gitignore 中排除，不进 Git）。
  - SSH 密码仅在单次请求内存中传递，绝不写入任何磁盘文件、日志或 Git 仓库。
  - 支持一键安装 ~/.ssh/id_ed25519 公钥到云端，实现长期免密推送。
"""

from __future__ import annotations

import json
import posixpath
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from .config import LedgerConfig
from .db import LedgerDB
from .sync_delta import export_delta
from .updater import run_one_click_update

LogCallback = Callable[[str], None]


def _default_ssh_key_paths() -> List[Path]:
    ssh_dir = Path.home() / ".ssh"
    return [ssh_dir / "id_ed25519", ssh_dir / "id_rsa"]


def find_local_ssh_key() -> Optional[Path]:
    for p in _default_ssh_key_paths():
        if p.exists():
            return p
    return None


def _conf_path(project_root: Path) -> Path:
    return project_root / ".cloud_sync.env"


def load_cloud_config(project_root: Path) -> Dict[str, Any]:
    conf: Dict[str, Any] = {
        "cloud_host": "",
        "cloud_app_dir": "/opt/zhijiang-ledger",
        "public_url": "https://zjdb.mprlzy.top/ledger",
        "service_name": "zhijiang-ledger",
    }
    p = _conf_path(project_root)
    if p.exists():
        for raw_line in p.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip().upper()
            v = v.strip()
            if k == "CLOUD_HOST":
                conf["cloud_host"] = v
            elif k == "CLOUD_APP_DIR" and v:
                conf["cloud_app_dir"] = v
            elif k == "PUBLIC_URL" and v:
                conf["public_url"] = v.rstrip("/")
            elif k == "SERVICE_NAME" and v:
                conf["service_name"] = v
    key_path = find_local_ssh_key()
    conf["has_ssh_key"] = key_path is not None
    conf["ssh_key_path"] = str(key_path) if key_path else ""
    return conf


def save_cloud_config(
    project_root: Path,
    *,
    cloud_host: str,
    cloud_app_dir: str = "/opt/zhijiang-ledger",
    public_url: str = "https://zjdb.mprlzy.top/ledger",
    service_name: str = "zhijiang-ledger",
) -> Dict[str, Any]:
    host = (cloud_host or "").strip()
    if host and "@" not in host:
        host = f"root@{host}"
    app_dir = (cloud_app_dir or "/opt/zhijiang-ledger").strip()
    pub = (public_url or "https://zjdb.mprlzy.top/ledger").strip().rstrip("/")
    svc = (service_name or "zhijiang-ledger").strip()
    lines = [
        f"CLOUD_HOST={host}",
        f"CLOUD_APP_DIR={app_dir}",
        f"PUBLIC_URL={pub}",
        f"SERVICE_NAME={svc}",
    ]
    _conf_path(project_root).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return load_cloud_config(project_root)


def _parse_ssh_target(cloud_host: str) -> Tuple[str, str, int]:
    raw = (cloud_host or "").strip()
    if not raw:
        raise ValueError("请先填写云端服务器地址（例如 root@47.xx.xx.xx）")
    user = "root"
    host_part = raw
    if "@" in raw:
        user, host_part = raw.split("@", 1)
    port = 22
    if ":" in host_part:
        host_part, p_str = host_part.rsplit(":", 1)
        if p_str.isdigit():
            port = int(p_str)
    return user.strip(), host_part.strip(), port


def _open_ssh_client(cloud_host: str, password: Optional[str] = None):
    try:
        import paramiko
    except ImportError as exc:
        raise RuntimeError(
            "本地 Python 环境缺少 paramiko，请安装 paramiko 后再使用网页端 SSH 推送。"
        ) from exc

    user, hostname, port = _parse_ssh_target(cloud_host)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    key_path = find_local_ssh_key()
    pwd = (password or "").strip() or None
    connect_kwargs: Dict[str, Any] = {
        "hostname": hostname,
        "port": port,
        "username": user,
        "timeout": 15,
        "banner_timeout": 15,
        "auth_timeout": 15,
    }
    if pwd:
        connect_kwargs["password"] = pwd
        connect_kwargs["look_for_keys"] = True
        connect_kwargs["allow_agent"] = True
    elif key_path:
        connect_kwargs["key_filename"] = str(key_path)
        connect_kwargs["look_for_keys"] = True
        connect_kwargs["allow_agent"] = True
    else:
        raise RuntimeError("尚未配置 SSH 免密密钥，请在界面中输入服务器 SSH 密码或先点击「一键配置 SSH 免密登录」。")

    client.connect(**connect_kwargs)
    return client


def _exec_remote(client, cmd: str, *, timeout: int = 180) -> Tuple[int, str, str]:
    _, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode("utf-8", errors="replace")
    err = stderr.read().decode("utf-8", errors="replace")
    code = stdout.channel.recv_exit_status()
    return code, out, err


def setup_ssh_key(cloud_host: str, password: str, log_cb: LogCallback) -> Dict[str, Any]:
    """一键在本地生成 Ed25519 密钥并将公钥写入云端 authorized_keys."""
    if not (password or "").strip():
        raise ValueError("首次配置 SSH 免密登录需要输入一次服务器 SSH 密码。")

    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    priv_path = ssh_dir / "id_ed25519"
    pub_path = ssh_dir / "id_ed25519.pub"

    if not priv_path.exists() or not pub_path.exists():
        log_cb("正在本地生成 SSH Ed25519 密钥对 (~/.ssh/id_ed25519)...")
        ssh_keygen = shutil.which("ssh-keygen")
        if not ssh_keygen:
            raise RuntimeError("系统未找到 ssh-keygen 命令。")
        res = subprocess.run(
            [ssh_keygen, "-t", "ed25519", "-N", "", "-f", str(priv_path), "-C", "zhijiang-ledger-admin"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"生成 SSH 密钥失败: {res.stderr or res.stdout}")
    else:
        log_cb(f"检测到已有本机密钥: {priv_path}")

    pub_key = pub_path.read_text(encoding="utf-8").strip()
    if not pub_key:
        raise RuntimeError("读取本机公钥失败。")

    log_cb(f"正在连接 {cloud_host} 写入 ~/.ssh/authorized_keys ...")
    client = _open_ssh_client(cloud_host, password=password)
    try:
        safe_pub = pub_key.replace("'", "'\"'\"'")
        cmd = (
            "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            "touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && "
            f"grep -qxF '{safe_pub}' ~/.ssh/authorized_keys || echo '{safe_pub}' >> ~/.ssh/authorized_keys"
        )
        code, out, err = _exec_remote(client, cmd, timeout=30)
        if code != 0:
            raise RuntimeError(f"写入云端 authorized_keys 失败: {err or out}")
    finally:
        client.close()

    log_cb("正在验证免密 SSH 登录...")
    verify_client = _open_ssh_client(cloud_host, password=None)
    try:
        code, out, _ = _exec_remote(verify_client, "echo ssh_key_ok", timeout=15)
        if code != 0 or "ssh_key_ok" not in out:
            raise RuntimeError("免密登录验证未通过，请检查服务器 sshd PubkeyAuthentication 配置。")
    finally:
        verify_client.close()

    log_cb("✅ SSH 免密登录配置成功！以后一键推送上云不再需要输入密码。")
    return {"ok": True, "key_path": str(priv_path)}


def _fetch_live_stats(public_url: str) -> Optional[Dict[str, Any]]:
    if not public_url:
        return None
    try:
        r = httpx.get(
            f"{public_url.rstrip('/')}/api/v1/stats",
            headers={
                "Cache-Control": "no-cache",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ZhijiangLedgerAdmin/1.0",
            },
            timeout=15.0,
        )
        if r.status_code == 200:
            return r.json()
    except Exception:
        return None
    return None


def _wal_checkpoint_and_export(db: LedgerDB, cfg: LedgerConfig, log_cb: LogCallback) -> Tuple[Path, Path]:
    log_cb("正在执行 SQLite WAL checkpoint 并刷新前端静态快照...")
    conn = sqlite3.connect(str(cfg.ledger_db_path), timeout=30.0)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        conn.close()
    snap_path = cfg.project_root / "frontend" / "data" / "ledger_snapshot.json"
    snap = db.export_public_snapshot(snap_path, cfg.meta)
    size_kb = round(cfg.ledger_db_path.stat().st_size / 1024, 1)
    log_cb(f"本地数据就绪：ledger.db ({size_kb} KB)，公开账目 {snap['total']} 笔。")
    return cfg.ledger_db_path, snap_path


def _sftp_upload_atomic(client, local_path: Path, remote_path: str, log_cb: LogCallback) -> None:
    remote_dir = posixpath.dirname(remote_path)
    tmp_remote = f"{remote_path}.uploading.{int(time.time())}"
    code, _, err = _exec_remote(client, f"mkdir -p '{remote_dir}'", timeout=20)
    if code != 0:
        raise RuntimeError(f"创建远端目录失败: {err}")
    sftp = client.open_sftp()
    try:
        sftp.put(str(local_path), tmp_remote)
    finally:
        sftp.close()
    cmd = f"mv -f '{tmp_remote}' '{remote_path}'"
    if remote_path.endswith(".db"):
        cmd += f" && rm -f '{remote_path}-wal' '{remote_path}-shm'"
    code, _, err = _exec_remote(client, cmd, timeout=20)
    if code != 0:
        raise RuntimeError(f"原子替换远端文件失败: {err}")
    log_cb(f"已上传并替换远端文件：{remote_path}")


def _pull_remote_code(client, app_dir: str, log_cb: LogCallback) -> None:
    log_cb(f"正在云端 {app_dir} 拉取最新 GitHub 代码...")
    cmd = (
        f"set -e; cd '{app_dir}'; "
        "git checkout -- frontend/data/ledger_snapshot.json config/announcements.json 2>/dev/null || true; "
        "git pull --ff-only origin main; "
        "if [ -f data/ledger.db ]; then .venv/bin/python run.py export-static >/dev/null; fi"
    )
    code, out, err = _exec_remote(client, cmd, timeout=90)
    if code != 0:
        raise RuntimeError(f"云端 git pull 失败: {err or out}")
    for ln in (out or "").strip().splitlines():
        log_cb(f"[git] {ln}")


def _restart_remote_service(client, service_name: str, log_cb: LogCallback) -> None:
    svc = (service_name or "zhijiang-ledger").strip()
    log_cb(f"正在重启云端只读服务 {svc} ...")
    cmd = f"systemctl restart '{svc}' && sleep 1 && systemctl is-active '{svc}'"
    code, out, err = _exec_remote(client, cmd, timeout=45)
    if code != 0 or "active" not in (out or ""):
        raise RuntimeError(f"重启云端服务失败: {err or out}")
    log_cb(f"[云端服务] {svc} -> {(out or '').strip()}")


def _sync_delta_over_ssh(
    client,
    db: LedgerDB,
    cfg: LedgerConfig,
    app_dir: str,
    log_cb: LogCallback,
    *,
    chunk_items: int = 400,
) -> Dict[str, Any]:
    """与云端比对轻量清单并分批热写入增量补丁（SQLite WAL 零停服，不重启服务）."""
    tmp_dir = cfg.project_root / "data" / "tmp_sync"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    delta_file = tmp_dir / f"ledger_delta_{int(time.time())}.json.gz"
    remote_delta = f"/tmp/zhijiang_ledger_delta_{int(time.time())}.json.gz"

    batch_round = 0
    total_applied = 0
    total_deleted = 0
    total_mentions = 0
    total_fulfillments = 0
    last_export: Dict[str, Any] = {}

    try:
        while True:
            batch_round += 1
            code, out, err = _exec_remote(
                client,
                f"set -e; cd '{app_dir}'; .venv/bin/python run.py sync-manifest",
                timeout=60,
            )
            if code != 0:
                detail = (err or out or "").strip()
                if "invalid choice: 'sync-manifest'" in detail:
                    raise RuntimeError(
                        "云端代码尚未包含增量热同步命令 (sync-manifest)，请先执行一次「拉取 GitHub 代码 + 增量同步数据」更新云端代码。"
                    )
                raise RuntimeError(f"拉取云端账本清单失败: {detail}")

            remote_manifest = json.loads(out.strip()) if out.strip() else {}
            exp = export_delta(db, remote_manifest, delta_file, max_items=chunk_items)
            last_export = exp

            items_changed = int(exp.get("items_changed", 0))
            items_deleted = int(exp.get("items_deleted", 0))
            items_remaining = int(exp.get("items_remaining", 0))

            if batch_round == 1:
                log_cb(
                    f"账本差异比对完成：本地 {exp['local_items']} 笔 / 云端 {exp['remote_items']} 笔 | "
                    f"需同步 {exp.get('items_total_changed', items_changed)} 笔"
                    f"（新增 {exp['items_new']}，更新 {exp['items_updated']}，删除 {exp.get('items_total_deleted', items_deleted)}）"
                )
                if int(exp.get("deletes_skipped_safety", 0)) > 0:
                    log_cb(
                        f"⚠️ 触发防误删保护：检测到 {exp['deletes_skipped_safety']} 笔差异删除超过安全阈值，已跳过删除（如需重建请使用全量覆盖模式）。"
                    )

            if items_changed <= 0 and items_deleted <= 0:
                if batch_round == 1:
                    log_cb("✅ 云端账本数据已与本地 100% 一致，无需上传数据补丁。")
                break

            batch_tag = f"（第 {batch_round} 批，剩余 {items_remaining} 笔）" if (batch_round > 1 or items_remaining > 0) else ""
            log_cb(
                f"正在上传增量补丁{batch_tag}：{items_changed} 笔变动 / {items_deleted} 笔删除"
                f"（证据 {exp['mentions_exported']} 条，还债 {exp['fulfillments_exported']} 条，补丁仅 {exp['delta_size_kb']} KB）..."
            )
            sftp = client.open_sftp()
            try:
                sftp.put(str(delta_file), remote_delta)
            finally:
                sftp.close()

            log_cb(f"正在云端 WAL 模式热写入账本并刷新静态快照{batch_tag}（零停服）...")
            code, out, err = _exec_remote(
                client,
                f"set -e; cd '{app_dir}'; .venv/bin/python run.py apply-delta '{remote_delta}' && rm -f '{remote_delta}'",
                timeout=180,
            )
            if code != 0:
                raise RuntimeError(f"云端热合并账本补丁失败: {(err or out).strip()}")

            cur_apply = json.loads(out.strip())
            total_applied += int(cur_apply.get("items_applied", 0))
            total_deleted += int(cur_apply.get("items_deleted", 0))
            total_mentions += int(cur_apply.get("mentions_written", 0))
            total_fulfillments += int(cur_apply.get("fulfillments_written", 0))

            if items_remaining <= 0:
                break
    finally:
        delta_file.unlink(missing_ok=True)

    if total_applied > 0 or total_deleted > 0:
        del_note = f"，删除 {total_deleted} 笔" if total_deleted else ""
        log_cb(
            f"✅ 增量热写入完成：更新 {total_applied} 笔账目"
            f"（证据 {total_mentions} 条 / 还债 {total_fulfillments} 条{del_note}），云端静态快照已同步刷新。"
        )

    return {
        "items_applied": total_applied,
        "items_deleted": total_deleted,
        "mentions_written": total_mentions,
        "fulfillments_written": total_fulfillments,
        "last_export": last_export,
    }


def sync_ledger_to_cloud(
    db: LedgerDB,
    cfg: LedgerConfig,
    conf: Dict[str, Any],
    *,
    mode: str = "db_sync_only",
    password: Optional[str] = None,
    log_cb: LogCallback = lambda _: None,
) -> Dict[str, Any]:
    """执行一键云端同步任务（默认采用与《枝江数据库》一致的增量 WAL 热同步，零停服、秒级生效）.

    mode:
      - db_sync_only       : 增量热同步变动账目 + 站点公告（SQLite WAL 零停服，不重启云端服务）
      - announcements_only : 仅同步 config/announcements.json（零停服，不重启）
      - code_only          : 仅拉取云端 GitHub 最新代码并重启服务
      - code_and_db        : 拉取云端最新代码 + 增量热同步账本数据与公告 + 重启服务
      - full_sync          : 先在本地执行一键增量更新，再拉取代码 + 增量热同步账本数据与公告 + 重启服务
      - full_overwrite     : 兜底重建：执行 WAL checkpoint 后全量上传 ledger.db 与静态快照并重启服务
    """
    cloud_host = (conf.get("cloud_host") or "").strip()
    app_dir = (conf.get("cloud_app_dir") or "/opt/zhijiang-ledger").strip().rstrip("/")
    public_url = (conf.get("public_url") or "").strip().rstrip("/")
    service_name = (conf.get("service_name") or "zhijiang-ledger").strip()

    if not cloud_host:
        raise ValueError("请先填写并保存云端服务器地址（例如 root@47.xx.xx.xx）。")

    t0 = time.perf_counter()
    local_update_res: Optional[Dict[str, Any]] = None
    delta_res: Optional[Dict[str, Any]] = None

    before_stats = _fetch_live_stats(public_url)
    if before_stats:
        log_cb(
            f"[同步前线上] 公开账目 {before_stats.get('total_items', 0)} 笔，"
            f"综合履约率 {before_stats.get('overall_fulfillment_rate', 0)}%"
        )

    if mode == "full_sync":
        log_cb("[Step 1] 正在执行本地一键增量更新流水线...")
        local_update_res = run_one_click_update(
            db,
            cfg,
            incremental=True,
            run_mine=True,
            run_match=True,
            run_auto_review=True,
            run_export_batches=False,
            run_export_static=True,
        )
        for st in local_update_res.get("steps") or []:
            log_cb(f"  · {st['label']}: {st['summary']} ({st['elapsed_sec']}s)")

    need_delta = mode in ("db_sync_only", "code_and_db", "full_sync")
    need_full_overwrite = mode == "full_overwrite"
    need_code = mode in ("code_only", "code_and_db", "full_sync")
    need_ann = mode in ("announcements_only", "db_sync_only", "code_and_db", "full_sync", "full_overwrite")
    need_restart = mode in ("code_only", "code_and_db", "full_sync", "full_overwrite")

    db_path: Optional[Path] = None
    snap_path: Optional[Path] = None
    if need_full_overwrite:
        db_path, snap_path = _wal_checkpoint_and_export(db, cfg, log_cb)
    elif need_delta and mode != "full_sync":
        # 顺便保持本地静态快照与本地数据库同步
        local_snap = cfg.project_root / "frontend" / "data" / "ledger_snapshot.json"
        db.export_public_snapshot(local_snap, cfg.meta, project_root=cfg.project_root)

    ann_path = cfg.project_root / "config" / "announcements.json"

    log_cb(f"正在通过 SSH 连接云端服务器 {cloud_host} ...")
    client = _open_ssh_client(cloud_host, password=password)
    try:
        if need_code:
            _pull_remote_code(client, app_dir, log_cb)
        if need_ann and ann_path.exists():
            _sftp_upload_atomic(client, ann_path, f"{app_dir}/config/announcements.json", log_cb)
        if need_delta:
            delta_res = _sync_delta_over_ssh(client, db, cfg, app_dir, log_cb)
        elif need_full_overwrite and db_path and snap_path:
            _sftp_upload_atomic(client, db_path, f"{app_dir}/data/ledger.db", log_cb)
            if snap_path.exists():
                _sftp_upload_atomic(client, snap_path, f"{app_dir}/frontend/data/ledger_snapshot.json", log_cb)
        if need_restart:
            _restart_remote_service(client, service_name, log_cb)
    finally:
        client.close()

    live_stats = _fetch_live_stats(public_url)
    elapsed = round(time.perf_counter() - t0, 2)
    if live_stats:
        diff_txt = ""
        if before_stats:
            d_cnt = int(live_stats.get("total_items", 0)) - int(before_stats.get("total_items", 0))
            diff_txt = f"（{d_cnt:+d}）"
        hot_tag = " · 零停服热生效" if not need_restart else ""
        log_cb(
            f"✅ 线上核验通过：{public_url}/ — 共 {live_stats.get('total_items', 0)} 笔公开账目{diff_txt}，"
            f"综合履约率 {live_stats.get('overall_fulfillment_rate', 0)}%{hot_tag}（总耗时 {elapsed}s）"
        )
    else:
        log_cb(f"✅ 云端同步完成（总耗时 {elapsed}s；未能直接拉取公开站统计，请打开浏览器核对）")

    return {
        "ok": True,
        "mode": mode,
        "elapsed_sec": elapsed,
        "restarted": need_restart,
        "delta": delta_res,
        "local_update": local_update_res,
        "live_stats": live_stats,
    }
