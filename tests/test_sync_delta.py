"""增量 WAL 热同步引擎端到端测试（manifest / delta / 合并删除 / FK 兼容 / 分批 / 零停服热生效）."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import create_app
from zhijiang_ledger.config import LedgerConfig, load_config
from zhijiang_ledger.db import LedgerDB
from zhijiang_ledger.sync_delta import apply_delta, build_manifest, export_delta


def _seed_local_db(local_db: LedgerDB) -> dict[str, int]:
    """写入候选表 + 多条账目（含 candidate_id 外键、多条证据与还债成果）."""
    local_db.upsert_candidates(
        [
            {
                "episode_key": "BV1TEST0001:1:100",
                "bvid": "BV1TEST0001",
                "page": 1,
                "pub_date": "2026-12-10",
                "up_name": "嘉然",
                "video_title": "测试直播1",
                "hit_start_sec": 100.0,
                "window_start_sec": 55.0,
                "window_end_sec": 125.0,
                "primary_speaker": "嘉然",
                "hit_text": "下次唱不怕",
                "context": [{"t": 100.0, "speaker": "嘉然", "text": "下次唱不怕", "is_hit": True}],
            }
        ]
    )
    cands, _ = local_db.list_candidates(limit=5)
    cand_id = cands[0]["id"]

    id1, _ = local_db.create_or_merge_item(
        members=["嘉然"],
        category="song",
        work_title="不怕",
        status="owed",
        promise_strength="casual",
        summary="粉丝点歌《不怕》，嘉然答应学一下。",
        tags=["神兵小将", "翻唱"],
        aliases=["神兵小将片尾曲"],
        source_type="manual",
        confidence=1.0,
        mention={
            "candidate_id": cand_id,
            "mention_type": "origin",
            "bvid": "BV1TEST0001",
            "page": 1,
            "start_sec": 100.0,
            "end_sec": 110.0,
            "pub_date": "2026-12-10",
            "up_name": "嘉然",
            "speaker_name": "嘉然",
            "video_title": "测试直播1",
            "quote": "那我码一下这首歌",
            "context_snapshot": [{"t": 100.0, "speaker": "嘉然", "text": "那我码一下这首歌", "is_hit": True}],
        },
        auto_merge=False,
    )

    id2, _ = local_db.create_or_merge_item(
        members=["乃琳"],
        category="song",
        work_title="Lonely Christmas",
        status="fulfilled",
        promise_strength="firm",
        summary="乃琳立账唱粤语版。",
        tags=["粤语版"],
        source_type="gemini",
        confidence=0.95,
        mention={
            "mention_type": "origin",
            "bvid": "BV1TEST0002",
            "page": 1,
            "start_sec": 200.0,
            "pub_date": "2026-12-02",
            "up_name": "乃琳",
            "speaker_name": "乃琳",
            "video_title": "测试直播2",
            "quote": "可以先记账",
        },
        fulfillment={
            "fulfill_type": "live_replay",
            "bvid": "BV1TEST0003",
            "page": 1,
            "start_sec": 500.0,
            "title": "还债歌回",
            "pub_date": "2026-12-12",
            "note": "完整版",
            "verified": True,
        },
        auto_merge=False,
    )

    id3, _ = local_db.create_or_merge_item(
        members=["嘉然"],
        category="song",
        work_title="不怕（重复条目）",
        status="owed",
        summary="准备合并到 id1 的重复条目。",
        mention={
            "mention_type": "remind",
            "bvid": "BV1TEST0004",
            "page": 1,
            "start_sec": 300.0,
            "pub_date": "2026-12-15",
            "up_name": "嘉然",
            "speaker_name": "嘉然",
            "video_title": "测试直播4",
            "quote": "又提到不怕了",
        },
        fulfillment={
            "fulfill_type": "clip",
            "bvid": "BV1TEST0005",
            "page": 1,
            "start_sec": 12.0,
            "title": "清唱切片",
            "pub_date": "2026-12-16",
            "verified": False,
        },
        auto_merge=False,
    )
    return {"id1": id1, "id2": id2, "id3": id3, "cand_id": cand_id}


def test_incremental_sync_lifecycle_and_hot_reload(tmp_path: Path) -> None:
    local_db = LedgerDB(tmp_path / "local_ledger.db")
    cloud_db = LedgerDB(tmp_path / "cloud_ledger.db")
    cloud_snap = tmp_path / "cloud_frontend" / "data" / "ledger_snapshot.json"
    delta_file = tmp_path / "delta.json.gz"

    ids = _seed_local_db(local_db)
    base_cfg = load_config()

    # 挂载模拟云端只读 public_app（全程不重启！）
    cloud_cfg = LedgerConfig(
        project_root=tmp_path / "cloud_proj",
        corpus_db_path=tmp_path / "missing_corpus.db",
        ledger_db_path=cloud_db.db_path,
        enable_admin=False,
        meta=base_cfg.meta,
    )
    pub_app = create_app(enable_admin=False, serve_frontend=False, anti_scrape=False, cfg=cloud_cfg)
    pub_client = TestClient(pub_app)

    # 预热云端缓存（初始 0 笔）
    st0 = pub_client.get("/api/v1/stats").json()
    assert st0["total_items"] == 0

    # 1. 首次增量同步（云端无 candidates 表记录，验证 candidate_id 外键安全置 NULL）
    rem_manifest = build_manifest(cloud_db)
    exp1 = export_delta(local_db, rem_manifest, delta_file)
    assert exp1["items_new"] == 3
    assert exp1["items_updated"] == 0
    assert exp1["items_deleted"] == 0

    ap1 = apply_delta(
        cloud_db,
        delta_file,
        refresh_static=True,
        meta=base_cfg.meta,
        snapshot_path=cloud_snap,
        project_root=cloud_cfg.project_root,
    )
    assert ap1["items_applied"] == 3
    assert ap1["mentions_written"] == 3
    assert ap1["fulfillments_written"] == 2
    assert ap1["snapshot_refreshed"] is True
    assert cloud_snap.exists()

    # 云端只读接口无需重启即可立刻看到最新数据（WAL 热生效）
    st1 = pub_client.get("/api/v1/stats").json()
    assert st1["total_items"] == 3
    item1_live = pub_client.get(f"/api/v1/items/{ids['id1']}").json()
    assert item1_live["work_title"] == "不怕"
    assert item1_live["mentions"][0]["quote"] == "那我码一下这首歌"
    assert item1_live["mentions"][0]["candidate_id"] is None

    # 2. 幂等性校验：虽然本地有 candidate_id 而云端为 NULL，二次比对必须 0 差异！
    exp2 = export_delta(local_db, build_manifest(cloud_db), delta_file)
    assert exp2["items_changed"] == 0
    assert exp2["items_deleted"] == 0

    # 3. 局部修改：仅改 id1 的 summary + 新增一条还债记录 + 合并 id3 到 id1（触发删除 + 子表迁移）
    local_db.update_item(ids["id1"], {"summary": "更新后的摘要：嘉然答应学唱《不怕》。"})
    local_db.merge_items(ids["id1"], ids["id3"])
    fid = local_db.add_fulfillment(
        ids["id1"],
        {
            "fulfill_type": "official_video",
            "bvid": "BV1TEST9999",
            "page": 1,
            "start_sec": 0.0,
            "title": "《不怕》正式翻唱",
            "pub_date": "2026-12-20",
            "verified": True,
        },
    )
    assert fid > 0

    exp3 = export_delta(local_db, build_manifest(cloud_db), delta_file)
    assert exp3["items_changed"] == 1  # 只传变动了的 id1，未碰 id2！
    assert exp3["items_updated"] == 1
    assert exp3["items_deleted"] == 1  # id3 已合并删除

    ap3 = apply_delta(
        cloud_db,
        delta_file,
        refresh_static=True,
        meta=base_cfg.meta,
        snapshot_path=cloud_snap,
        project_root=cloud_cfg.project_root,
    )
    assert ap3["items_applied"] == 1
    assert ap3["items_deleted"] == 1

    # 再次零停服热验云端公网接口
    st3 = pub_client.get("/api/v1/stats").json()
    assert st3["total_items"] == 2
    assert st3["status_counts"]["fulfilled"] == 2
    assert pub_client.get(f"/api/v1/items/{ids['id3']}").status_code == 404

    item1_after = pub_client.get(f"/api/v1/items/{ids['id1']}").json()
    assert item1_after["status"] == "fulfilled"
    assert item1_after["summary"] == "更新后的摘要：嘉然答应学唱《不怕》。"
    assert item1_after["mention_count"] == 2
    assert len(item1_after["fulfillments"]) == 1  # 公网仅显示 verified=1

    # 静态快照也已原子更新
    snap_data = json.loads(cloud_snap.read_text(encoding="utf-8"))
    assert snap_data["total"] == 2

    # 再次比对，彻底 0 差异
    exp4 = export_delta(local_db, build_manifest(cloud_db), delta_file)
    assert exp4["items_changed"] == 0
    assert exp4["items_deleted"] == 0


def test_chunked_export_and_delete_safety_guard(tmp_path: Path) -> None:
    local_db = LedgerDB(tmp_path / "local.db")
    cloud_db = LedgerDB(tmp_path / "cloud.db")
    delta_file = tmp_path / "chunk.json.gz"

    # 本地插入 5 条
    created_ids = []
    for i in range(5):
        iid, _ = local_db.create_or_merge_item(
            members=["嘉然"],
            category="song",
            work_title=f"测试歌曲{i}",
            status="owed",
            summary=f"摘要{i}",
            auto_merge=False,
        )
        created_ids.append(iid)

    # 云端预先放入 1 条将被删除的旧条目（id=9999）
    with cloud_db.connect() as conn:
        conn.execute(
            """
            INSERT INTO ledger_items (
                id, members_json, members_key, category, work_title, norm_title,
                status, promise_strength, first_promised_date, last_mentioned_date,
                summary, is_public
            ) VALUES (9999, '["嘉然"]', '嘉然', 'song', '旧条目', '旧条目', 'owed', 'casual', '2026-01-01', '2026-01-01', '旧', 1)
            """
        )

    # 按 max_items=2 分 3 批同步，删除指令应仅在最后一批下发
    rounds = 0
    while True:
        rounds += 1
        exp = export_delta(local_db, build_manifest(cloud_db), delta_file, max_items=2)
        if exp["items_changed"] == 0 and exp["items_deleted"] == 0:
            break
        if exp["items_remaining"] > 0:
            assert exp["items_deleted"] == 0
        else:
            assert exp["items_deleted"] == 1
        apply_delta(cloud_db, delta_file, refresh_static=False)
        assert rounds <= 4

    assert rounds == 4  # 3 批写入 + 第 4 轮确认 0 差异
    assert cloud_db.get_item(9999) is None
    assert len(build_manifest(cloud_db)) == 5

    # 防误清库保护：模拟云端有 100 条、本地只剩 1 条时拒绝批量删除
    fake_remote = {str(i): {"hash": "deadbeef", "updated_at": "", "status": "owed", "is_public": 1} for i in range(1000, 1100)}
    exp_guard = export_delta(local_db, fake_remote, delta_file)
    assert exp_guard["items_deleted"] == 0
    assert exp_guard["deletes_skipped_safety"] == 100


def test_cli_delta_subcommands(tmp_path: Path) -> None:
    local_path = tmp_path / "cli_local.db"
    cloud_path = tmp_path / "cli_cloud.db"
    manifest_file = tmp_path / "manifest.json"
    delta_file = tmp_path / "cli_delta.json.gz"

    db_local = LedgerDB(local_path)
    db_local.create_or_merge_item(
        members=["思诺"],
        category="song",
        work_title="CLI测试歌曲",
        status="owed",
        summary="CLI 增量同步测试",
        auto_merge=False,
    )
    LedgerDB(cloud_path)

    env_cloud = {**__import__("os").environ, "LEDGER_DB_PATH": str(cloud_path)}
    env_local = {**__import__("os").environ, "LEDGER_DB_PATH": str(local_path)}

    p1 = subprocess.run(
        [sys.executable, "run.py", "sync-manifest"],
        env=env_cloud,
        capture_output=True,
        text=True,
        check=True,
    )
    manifest_file.write_text(p1.stdout.strip(), encoding="utf-8")
    assert json.loads(p1.stdout.strip()) == {}

    p2 = subprocess.run(
        [sys.executable, "run.py", "export-delta", "--remote-manifest", str(manifest_file), "--out", str(delta_file)],
        env=env_local,
        capture_output=True,
        text=True,
        check=True,
    )
    exp = json.loads(p2.stdout.strip())
    assert exp["items_changed"] == 1
    assert delta_file.exists()

    p3 = subprocess.run(
        [sys.executable, "run.py", "apply-delta", str(delta_file), "--no-static"],
        env=env_cloud,
        capture_output=True,
        text=True,
        check=True,
    )
    ap = json.loads(p3.stdout.strip())
    assert ap["items_applied"] == 1
    assert ap["live_stats"]["total_items"] == 1
