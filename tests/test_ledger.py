"""枝江记账本端到端自动化测试."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import create_app
from zhijiang_ledger.config import LedgerConfig, load_config
from zhijiang_ledger.db import LedgerDB
from zhijiang_ledger.gemini_bridge import export_gemini_batches, import_gemini_response
from zhijiang_ledger.matcher import match_fulfillments_from_corpus
from zhijiang_ledger.miner import mine_candidates, tokenize_for_fts


def _create_mock_corpus(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bvid TEXT NOT NULL,
            page INTEGER NOT NULL DEFAULT 1,
            up_name TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            part_title TEXT NOT NULL DEFAULT '',
            pub_date TEXT NOT NULL,
            scene_type TEXT NOT NULL DEFAULT 'solo',
            is_visible INTEGER NOT NULL DEFAULT 1,
            extra_meta TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE subtitles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            up_name TEXT NOT NULL,
            bvid TEXT NOT NULL,
            page INTEGER NOT NULL DEFAULT 1,
            pub_date TEXT NOT NULL,
            start_sec REAL NOT NULL,
            end_sec REAL NOT NULL,
            content TEXT NOT NULL,
            content_fts TEXT NOT NULL DEFAULT '',
            scene_type TEXT NOT NULL DEFAULT 'solo',
            speaker_name TEXT NOT NULL DEFAULT '',
            is_visible INTEGER NOT NULL DEFAULT 1
        );
        CREATE VIRTUAL TABLE subtitles_fts USING fts5(
            content_fts, content='subtitles', content_rowid='id', tokenize='unicode61 remove_diacritics 0'
        );
        """
    )
    videos = [
        ("BV1PROMISE001", 1, "乃琳", "2026-12-02 乃琳杂谈歌回", "", "2026-12-02", "solo", 1, "{}"),
        ("BV1REMIND0002", 1, "乃琳", "2026-12-05 乃琳聊天回", "", "2026-12-05", "solo", 1, "{}"),
        ("BV1FULFILL003", 1, "乃琳", "2026-12-10 乃琳歌回 粤语版Lonely Christmas", "", "2026-12-10", "solo", 1, "{}"),
    ]
    conn.executemany(
        "INSERT INTO videos (bvid, page, up_name, title, part_title, pub_date, scene_type, is_visible, extra_meta) VALUES (?,?,?,?,?,?,?,?,?)",
        videos,
    )

    subs = [
        ("乃琳", "BV1PROMISE001", 1, "2026-12-02", 1910.0, 1914.0, "还有粤语版Lonely Christmas呢", "乃琳"),
        ("乃琳", "BV1PROMISE001", 1, "2026-12-02", 1932.0, 1936.0, "同学我要Lonely Christmas", "乃琳"),
        ("乃琳", "BV1PROMISE001", 1, "2026-12-02", 1937.0, 1940.0, "可以先记账", "乃琳"),
        ("乃琳", "BV1PROMISE001", 1, "2026-12-02", 2400.0, 2403.0, "我不准你们记账啊", "乃琳"),
        ("乃琳", "BV1REMIND0002", 1, "2026-12-05", 500.0, 505.0, "上次记账的Lonely Christmas我没忘下次唱", "乃琳"),
        ("乃琳", "BV1FULFILL003", 1, "2026-12-10", 800.0, 805.0, "今天来还债啦唱Lonely Christmas", "乃琳"),
    ]
    for up, bv, pg, dt, s, e, txt, spk in subs:
        fts = tokenize_for_fts(txt)
        cur = conn.execute(
            "INSERT INTO subtitles (up_name, bvid, page, pub_date, start_sec, end_sec, content, content_fts, speaker_name) VALUES (?,?,?,?,?,?,?,?,?)",
            (up, bv, pg, dt, s, e, txt, fts, spk),
        )
        conn.execute("INSERT INTO subtitles_fts(rowid, content_fts) VALUES (?, ?)", (cur.lastrowid, fts))
    conn.commit()
    conn.close()


def test_full_pipeline_and_api(tmp_path: Path) -> None:
    corpus_path = tmp_path / "mock_corpus.db"
    ledger_path = tmp_path / "ledger.db"
    exports_dir = tmp_path / "exports"
    _create_mock_corpus(corpus_path)

    db = LedgerDB(ledger_path)

    # 1. 只读挖掘
    mres = mine_candidates(corpus_path, db, min_priority=70)
    assert mres["inserted"] >= 3

    # 2. 导出 Gemini 批次
    eres = export_gemini_batches(db, exports_dir, batch_size=10, max_batches=5, min_priority=70)
    assert eres["exported_candidates"] >= 3
    batch_file = Path(eres["exported_batches"][0]["path"])
    assert batch_file.exists()
    content = batch_file.read_text(encoding="utf-8")
    assert "Lonely Christmas" in content
    assert "candidate_id" in content

    cands, _ = db.list_candidates(status="exported", limit=10)
    by_bv = {}
    for c in cands:
        by_bv.setdefault(c["bvid"], []).append(c)

    c_origin = [c for c in by_bv["BV1PROMISE001"] if c["hit_start_sec"] < 2000][0]
    c_noise = [c for c in by_bv["BV1PROMISE001"] if c["hit_start_sec"] > 2000][0]
    c_remind = by_bv["BV1REMIND0002"][0]

    # 3. 模拟 Gemini 网页版返回（带 markdown 围栏 + 解释文字 + 尾逗号 + 同歌名合并 + 过滤噪声）
    fake_gemini_reply = f"""
好的，以下是整理后的结果：

```json
[
  {{
    "candidate_id": {c_origin['id']},
    "is_valid_promise": true,
    "record_kind": "promise",
    "members": ["乃宝"],
    "category": "song",
    "work_title": "Lonely Christmas",
    "work_aliases": ["粤语版Lonely Christmas"],
    "promise_strength": "casual",
    "mention_type": "origin",
    "quote": "同学我要Lonely Christmas，可以先记账",
    "summary": "粉丝点歌粤语版《Lonely Christmas》，乃琳答应先记账。",
    "tags": ["粤语版"],
    "confidence": 0.96,
  }},
  {{
    "candidate_id": {c_noise['id']},
    "is_valid_promise": false,
    "reason": "仅吐槽不准记账"
  }},
  {{
    "candidate_id": {c_remind['id']},
    "is_valid_promise": true,
    "record_kind": "promise",
    "members": ["乃琳"],
    "category": "song",
    "work_title": "lonely christmas",
    "promise_strength": "firm",
    "mention_type": "remind",
    "quote": "上次记账的Lonely Christmas我没忘下次唱",
    "summary": "后续直播再次确认没忘。",
    "confidence": 0.93
  }}
]
```
希望能帮到你！
"""
    ires = import_gemini_response(db, fake_gemini_reply, source_name="test_batch")
    assert ires["created_items"] == 1
    assert ires["merged_items"] == 1
    assert ires["rejected_count"] == 1

    item_id = ires["touched_item_ids"][0]
    item = db.get_item(item_id)
    assert item is not None
    assert item["members"] == ["乃琳"]
    assert item["mention_count"] == 2
    assert item["first_promised_date"] == "2026-12-02"
    assert item["last_mentioned_date"] == "2026-12-05"

    # 4. 自动匹配还债线索
    match_res = match_fulfillments_from_corpus(corpus_path, db)
    assert match_res["corpus_clues_added"] >= 1
    item_after = db.get_item(item_id, include_unverified_fulfillments=True)
    assert item_after["unverified_fulfillment_count"] >= 1

    # 5. API 端到端测试（审批公开 -> 确认还债 -> 静态导出）
    base_cfg = load_config()
    cfg = LedgerConfig(
        project_root=base_cfg.project_root,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=exports_dir,
        imports_dir=tmp_path / "imports",
        enable_admin=True,
        meta=base_cfg.meta,
    )
    app = create_app(enable_admin=True, cfg=cfg)
    client = TestClient(app)

    # 审校前公开接口不展示 pending_review
    assert client.get("/api/v1/items").json()["total"] == 0

    # 审校通过
    r = client.patch(f"/api/v1/admin/items/{item_id}", json={"status": "owed"})
    assert r.status_code == 200
    assert client.get("/api/v1/items").json()["total"] == 1

    # 确认自动匹配到的还债线索
    fid = item_after["fulfillments"][0]["id"]
    rv = client.post(f"/api/v1/admin/fulfillments/{fid}/verify?verified=true&auto_mark_fulfilled=true")
    assert rv.status_code == 200

    pub_item = client.get(f"/api/v1/items/{item_id}").json()
    assert pub_item["status"] == "fulfilled"
    assert len(pub_item["fulfillments"]) == 1
    assert pub_item["days_to_fulfill"] == 8

    # 静态快照导出
    snap = db.export_public_snapshot(tmp_path / "snapshot.json", base_cfg.meta)
    assert snap["total"] == 1
    assert json.loads((tmp_path / "snapshot.json").read_text(encoding="utf-8"))["items"][0]["work_title"] == "Lonely Christmas"

    # 6. 验证 public_app 严格隔离（无 /debug、无 /api/v1/admin/*）且公开前端无后台入口
    pub_app = create_app(enable_admin=False, anti_scrape=False, cfg=cfg)
    pub_client = TestClient(pub_app)
    assert pub_client.get("/").status_code == 200
    assert "/admin" not in pub_client.get("/").text
    assert "/debug" not in pub_client.get("/").text
    assert pub_client.get("/debug").status_code == 404
    assert pub_client.get("/api/v1/admin/stats").status_code == 404

    # 7. 验证纯代码自动审校引擎
    from zhijiang_ledger.auto_reviewer import auto_review_items

    id_high, _ = db.create_or_merge_item(
        members=["嘉然"], category="dance", work_title="猫中毒翻跳",
        status="pending_review", confidence=0.95,
        mention={"bvid": "BV1PROMISE001", "page": 1, "start_sec": 100.0, "pub_date": "2026-12-01", "quote": "下次跳猫中毒"},
    )
    id_wait, _ = db.create_or_merge_item(
        members=["思诺"], category="song", work_title="待补名称（某首粤语歌）",
        status="pending_review", confidence=0.90,
        mention={"bvid": "BV1PROMISE001", "page": 1, "start_sec": 200.0, "pub_date": "2026-12-01", "quote": "下次唱这首"},
    )
    ar = auto_review_items(db, corpus_path, auto_match_fulfillments=False, dry_run=False)
    assert ar["auto_approved_count"] == 1
    assert ar["kept_for_human_count"] == 1
    assert db.get_item(id_high)["status"] == "owed"
    assert db.get_item(id_wait)["status"] == "pending_review"
    assert "留审原因" in db.get_item(id_wait)["note"]


def test_one_click_update_and_health_audit(tmp_path: Path) -> None:
    corpus_path = tmp_path / "mock_corpus.db"
    ledger_path = tmp_path / "ledger.db"
    exports_dir = tmp_path / "exports"
    proj_root = tmp_path / "proj"
    (proj_root / "frontend" / "data").mkdir(parents=True, exist_ok=True)
    _create_mock_corpus(corpus_path)

    base_cfg = load_config()
    cfg = LedgerConfig(
        project_root=proj_root,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=exports_dir,
        imports_dir=tmp_path / "imports",
        enable_admin=True,
        meta=base_cfg.meta,
    )
    app = create_app(enable_admin=True, cfg=cfg)
    client = TestClient(app)

    # 创建一条缺少上下文快照的公开账目 + 一条误公开的 rejected 账目
    db = LedgerDB(ledger_path)
    iid, _ = db.create_or_merge_item(
        members=["乃琳"],
        category="song",
        work_title="Lonely Christmas",
        status="owed",
        summary="粉丝点歌粤语版《Lonely Christmas》，乃琳答应先记账。",
        confidence=0.95,
        mention={
            "bvid": "BV1PROMISE001",
            "page": 1,
            "start_sec": 1937.0,
            "pub_date": "2026-12-02",
            "quote": "可以先记账",
        },
    )
    bad_id, _ = db.create_or_merge_item(
        members=["乃琳"],
        category="other",
        work_title="测试误报条目",
        status="rejected",
        summary="误报",
        confidence=0.2,
    )
    assert bad_id > 0

    # 1. sync-overview 正常返回
    ov = client.get("/api/v1/admin/sync-overview").json()
    assert ov["corpus_available"] is True
    assert ov["corpus_videos_total"] == 3
    assert ov["health"]["healthy"] is False  # 缺 context + rejected_still_public

    # 2. 一键增量更新自动补齐上下文、修复 rejected 标记、挖掘新场次、导出批次并刷新静态快照
    upd = client.post(
        "/api/v1/admin/one-click-update",
        json={"incremental": False, "min_priority": 70, "export_max_batches": 2},
    ).json()
    assert upd["ok"] is True
    assert len(upd["steps"]) >= 5
    assert upd["backfill"]["backfilled_mentions"] == 1
    assert upd["backfill"]["repaired_rejected_flags"] >= 1
    assert upd["health"]["healthy"] is True
    assert (proj_root / "frontend" / "data" / "ledger_snapshot.json").exists()

    # 3. 核查公开前端首页：结果区在总览榜之前，且绝对不含后台入口
    index_html = (base_cfg.project_root / "frontend" / "index.html").read_text(encoding="utf-8")
    assert index_html.index('id="resultsSection"') < index_html.index('id="boardsSection"')
    assert 'id="paginationTop"' in index_html
    assert "/debug" not in index_html
    assert "/admin" not in index_html


def test_bootstrap_live_subtitles_and_cloud_admin(tmp_path: Path) -> None:
    corpus_path = tmp_path / "mock_corpus.db"
    ledger_path = tmp_path / "ledger.db"
    proj_root = tmp_path / "proj"
    (proj_root / "frontend").mkdir(parents=True, exist_ok=True)
    _create_mock_corpus(corpus_path)

    base_cfg = load_config()
    cfg = LedgerConfig(
        project_root=proj_root,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=tmp_path / "exports",
        imports_dir=tmp_path / "imports",
        enable_admin=True,
        meta=base_cfg.meta,
    )
    db = LedgerDB(ledger_path)
    iid, _ = db.create_or_merge_item(
        members=["乃琳"],
        category="song",
        work_title="Lonely Christmas",
        status="owed",
        summary="粉丝点歌粤语版《Lonely Christmas》，乃琳答应先记账。",
        confidence=0.95,
        mention={
            "bvid": "BV1PROMISE001",
            "page": 1,
            "start_sec": 1937.0,
            "pub_date": "2026-12-02",
            "quote": "同学我要Lonely Christmas，可以先记账",
            "context_snapshot": [
                {"t": 1932.0, "speaker": "乃琳", "text": "同学我要Lonely Christmas", "is_hit": False},
                {"t": 1937.0, "speaker": "乃琳", "text": "可以先记账", "is_hit": True},
            ],
        },
    )

    pub_app = create_app(enable_admin=False, anti_scrape=False, serve_frontend=False, cfg=cfg)
    pub_client = TestClient(pub_app)

    # 1. 首屏聚合 bootstrap 接口：一次返回 meta + stats + items，且列表裁剪 context_snapshot 加速传输
    boot = pub_client.get("/api/v1/bootstrap?limit=20&offset=0").json()
    assert boot["total"] == 1
    assert "meta" in boot and "stats" in boot
    assert "context_snapshot" not in boot["items"][0]["mentions"][0]
    assert "可以先记账" in boot["items"][0]["mentions"][0]["quote"]

    # 2. 模拟用户在《枝江数据库》中实时修正字幕错别字
    cconn = sqlite3.connect(str(corpus_path))
    cconn.execute("UPDATE subtitles SET content = '已先记账啦' WHERE bvid = 'BV1PROMISE001' AND start_sec = 1937.0")
    cconn.commit()
    cconn.close()

    # 无需重启或重新导入，记账本列表 quote 与详情 context 均毫秒级实时生效
    list_after = pub_client.get("/api/v1/items?limit=20&offset=0").json()
    assert "已先记账啦" in list_after["items"][0]["mentions"][0]["quote"]

    detail_after = pub_client.get(f"/api/v1/items/{iid}").json()
    m0 = detail_after["mentions"][0]
    assert m0["context_live"] is True
    assert any(line["text"] == "已先记账啦" for line in m0["context_snapshot"])
    assert "已先记账啦" in m0["quote"]

    # 3. 公网模式彻底隔离云端推送接口；本地管理模式可正常读写配置与状态
    assert pub_client.get("/api/v1/admin/cloud/config").status_code == 404
    assert pub_client.get("/api/v1/admin/cloud/status").status_code == 404

    adm_app = create_app(enable_admin=True, anti_scrape=False, serve_frontend=False, cfg=cfg)
    adm_client = TestClient(adm_app)
    r_save = adm_client.post(
        "/api/v1/admin/cloud/config",
        json={
            "cloud_host": "root@1.2.3.4",
            "cloud_app_dir": "/opt/zhijiang-ledger",
            "public_url": "https://zjdb.mprlzy.top/ledger",
            "service_name": "zhijiang-ledger",
        },
    )
    assert r_save.status_code == 200
    assert r_save.json()["cloud_host"] == "root@1.2.3.4"
    assert adm_client.get("/api/v1/admin/cloud/status").json()["running"] is False


def test_one_click_incremental_does_not_drain_historical_pending(tmp_path: Path) -> None:
    """回归测试：一键增量更新无新场次时绝不反复从历史待提取池抽空生成新批次；有新场次时也只打包新增候选."""
    corpus_path = tmp_path / "mock_corpus.db"
    ledger_path = tmp_path / "ledger.db"
    exports_dir = tmp_path / "exports"
    proj_root = tmp_path / "proj"
    (proj_root / "frontend" / "data").mkdir(parents=True, exist_ok=True)
    _create_mock_corpus(corpus_path)

    base_cfg = load_config()
    cfg = LedgerConfig(
        project_root=proj_root,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=exports_dir,
        imports_dir=tmp_path / "imports",
        enable_admin=True,
        meta=base_cfg.meta,
    )
    db = LedgerDB(ledger_path)

    # 先完成一次全量挖掘，留下历史 pending 候选（不导出，模拟历史积压池）
    mres = mine_candidates(corpus_path, db, min_priority=70)
    assert mres["inserted"] >= 3
    _, initial_pending = db.list_candidates(status="pending", min_priority=75)
    assert initial_pending >= 2

    app = create_app(enable_admin=True, cfg=cfg)
    client = TestClient(app)

    # 连续点两次「一键增量更新」，此时语料库无新数据 -> 必须 0 新批次、历史积压数不变
    for _ in range(2):
        upd = client.post(
            "/api/v1/admin/one-click-update",
            json={"incremental": True, "min_priority": 70, "export_max_batches": 5},
        ).json()
        assert upd["ok"] is True
        assert upd["mine"]["inserted"] == 0
        assert upd["export_batches"]["exported_batches"] == []
        assert upd["export_batches"]["exported_candidates"] == 0

    _, pending_after_noop = db.list_candidates(status="pending", min_priority=75)
    assert pending_after_noop == initial_pending
    assert list(exports_dir.glob("batch_*.md")) == []

    # 向语料库新增一场新日期直播（含 1 条高分欠账）
    cconn = sqlite3.connect(str(corpus_path))
    cconn.execute(
        "INSERT INTO videos (bvid, page, up_name, title, part_title, pub_date, scene_type, is_visible, extra_meta) VALUES (?,?,?,?,?,?,?,?,?)",
        ("BV1NEWLIVE004", 1, "嘉然", "2026-12-15 嘉然杂谈", "", "2026-12-15", "solo", 1, "{}"),
    )
    txt = "这首新歌我先记账下次肯定唱"
    fts = tokenize_for_fts(txt)
    cur = cconn.execute(
        "INSERT INTO subtitles (up_name, bvid, page, pub_date, start_sec, end_sec, content, content_fts, speaker_name) VALUES (?,?,?,?,?,?,?,?,?)",
        ("嘉然", "BV1NEWLIVE004", 1, "2026-12-15", 600.0, 605.0, txt, fts, "嘉然"),
    )
    cconn.execute("INSERT INTO subtitles_fts(rowid, content_fts) VALUES (?, ?)", (cur.lastrowid, fts))
    cconn.commit()
    cconn.close()

    # 再点「一键增量更新」-> 只打包本次新增的 1 条候选，绝不夹带历史积压池
    upd_new = client.post(
        "/api/v1/admin/one-click-update",
        json={"incremental": True, "min_priority": 70, "export_max_batches": 5},
    ).json()
    assert upd_new["mine"]["inserted"] == 1
    assert len(upd_new["export_batches"]["exported_batches"]) == 1
    assert upd_new["export_batches"]["exported_candidates"] == 1

    # 紧接着再点一次「一键增量更新」-> 再次 0 新批次（幂等）
    upd_again = client.post(
        "/api/v1/admin/one-click-update",
        json={"incremental": True, "min_priority": 70, "export_max_batches": 5},
    ).json()
    assert upd_again["mine"]["inserted"] == 0
    assert upd_again["export_batches"]["exported_batches"] == []

    # 而手动点击「再导出 5 个新批次」依然可以正常提取历史积压池
    manual = client.post(
        "/api/v1/admin/gemini/export-batches",
        json={"batch_size": 25, "max_batches": 5, "min_priority": 75},
    ).json()
    assert manual["exported_candidates"] == initial_pending


def test_visitor_metrics_tracking_and_bot_filter(tmp_path: Path) -> None:
    """验证与《枝江数据库》一致的独立访客(UV)/访问量(PV)统计、防爬虫过滤及独立 site_metrics.db."""
    corpus_path = tmp_path / "mock_corpus.db"
    ledger_path = tmp_path / "ledger.db"
    proj_root = tmp_path / "proj"
    (proj_root / "frontend").mkdir(parents=True, exist_ok=True)
    _create_mock_corpus(corpus_path)

    base_cfg = load_config()
    cfg = LedgerConfig(
        project_root=proj_root,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=tmp_path / "exports",
        imports_dir=tmp_path / "imports",
        enable_admin=False,
        meta=base_cfg.meta,
    )
    LedgerDB(ledger_path)
    pub_app = create_app(enable_admin=False, anti_scrape=False, serve_frontend=False, cfg=cfg)
    client = TestClient(pub_app)

    # 1. 不带 track=1 时只读不递增
    r0 = client.get("/api/v1/stats", headers={"User-Agent": "Mozilla/5.0 Chrome/130.0"}).json()
    assert r0["visitors"] == {"total_uv": 0, "total_pv": 0, "today_uv": 0, "today_pv": 0}

    # 2. 访客 A 首次访问 bootstrap?track=1 -> UV=1, PV=1
    ua_a = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15"
    r1 = client.get(
        "/api/v1/bootstrap?track=1",
        headers={"X-Forwarded-For": "1.2.3.4", "User-Agent": ua_a},
    ).json()
    assert r1["stats"]["visitors"] == {"total_uv": 1, "total_pv": 1, "today_uv": 1, "today_pv": 1}

    # 3. 同一访客 A 再次刷新 -> UV 仍为 1，PV 增至 2
    r2 = client.get(
        "/api/v1/bootstrap?track=1",
        headers={"X-Forwarded-For": "1.2.3.4", "User-Agent": ua_a},
    ).json()
    assert r2["stats"]["visitors"] == {"total_uv": 1, "total_pv": 2, "today_uv": 1, "today_pv": 2}

    # 4. 访客 B 访问 -> UV=2, PV=3
    r3 = client.get(
        "/api/v1/stats?track=1",
        headers={"X-Forwarded-For": "5.6.7.8", "User-Agent": "Mozilla/5.0 Windows NT 10.0"},
    ).json()
    assert r3["visitors"] == {"total_uv": 2, "total_pv": 3, "today_uv": 2, "today_pv": 3}

    # 5. 爬虫 UA 不计入统计
    r4 = client.get(
        "/api/v1/bootstrap?track=1",
        headers={"X-Forwarded-For": "9.9.9.9", "User-Agent": "Googlebot/2.1"},
    ).json()
    assert r4["stats"]["visitors"] == {"total_uv": 2, "total_pv": 3, "today_uv": 2, "today_pv": 3}

    # 6. 验证独立 site_metrics.db 文件创建在 ledger.db 同目录
    assert (tmp_path / "site_metrics.db").exists()


def test_gemini_web_ai_review_workflow(tmp_path: Path) -> None:
    """验证 Gemini 网页端 AI 复审工作流：打包审核提示词、Dry Run 预览、approve/reject/merge/keep."""
    corpus_path = tmp_path / "mock_corpus.db"
    ledger_path = tmp_path / "ledger.db"
    proj_root = tmp_path / "proj"
    (proj_root / "frontend" / "data").mkdir(parents=True, exist_ok=True)
    _create_mock_corpus(corpus_path)

    base_cfg = load_config()
    cfg = LedgerConfig(
        project_root=proj_root,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=tmp_path / "exports",
        imports_dir=tmp_path / "imports",
        enable_admin=True,
        meta=base_cfg.meta,
    )
    db = LedgerDB(ledger_path)

    # 已公开基准条目（用于测试 merge）
    id_target, _ = db.create_or_merge_item(
        members=["乃琳"], category="song", work_title="Lonely Christmas",
        status="owed", summary="粉丝点歌粤语版", confidence=0.95,
        mention={"bvid": "BV1PROMISE001", "page": 1, "start_sec": 1937.0, "pub_date": "2026-12-02", "quote": "可以先记账"},
    )
    # 4 条待审条目分别测 approve(纠错)、merge、reject、keep
    id_app, _ = db.create_or_merge_item(
        members=["嘉然"], category="dance", work_title="猫中度（错字）",
        status="pending_review", confidence=0.80,
        mention={"bvid": "BV1PROMISE001", "page": 1, "start_sec": 100.0, "pub_date": "2026-12-02", "quote": "下次跳猫中毒"},
    )
    id_mrg, _ = db.create_or_merge_item(
        members=["乃琳"], category="song", work_title="粤语版孤单圣诞节",
        status="pending_review", confidence=0.82,
        mention={"bvid": "BV1REMIND0002", "page": 1, "start_sec": 500.0, "pub_date": "2026-12-05", "quote": "下次唱"},
    )
    id_rej, _ = db.create_or_merge_item(
        members=["乃琳"], category="other", work_title="不准记账吐槽",
        status="pending_review", confidence=0.60,
        mention={"bvid": "BV1PROMISE001", "page": 1, "start_sec": 2400.0, "pub_date": "2026-12-02", "quote": "我不准你们记账啊"},
    )
    id_keep, _ = db.create_or_merge_item(
        members=["思诺"], category="song", work_title="待补名称（粤语歌）",
        status="pending_review", confidence=0.75,
        mention={"bvid": "BV1PROMISE001", "page": 1, "start_sec": 300.0, "pub_date": "2026-12-02", "quote": "下次唱这首"},
    )

    app = create_app(enable_admin=True, anti_scrape=False, serve_frontend=False, cfg=cfg)
    client = TestClient(app)

    pack = client.get("/api/v1/admin/gemini/review-pack?scope=pending_review&limit=40").json()
    assert pack["count"] == 4
    assert "Lonely Christmas" in pack["text"]
    assert f"item_id: {id_app}" in pack["text"]

    gemini_reply = f"""```json
[
  {{"item_id": {id_app}, "action": "approve", "work_title": "猫中毒", "reason": "纠正歌名错别字并公开"}},
  {{"item_id": {id_mrg}, "action": "merge", "target_id": {id_target}, "reason": "与 Lonely Christmas 为同一首歌"}},
  {{"item_id": {id_rej}, "action": "reject", "reason": "主播明确拒绝记账"}},
  {{"item_id": {id_keep}, "action": "keep", "reason": "需要看原片确认歌名"}}
]
```"""
    # 先 Dry Run 预览，不应改变数据库状态
    dry = client.post("/api/v1/admin/gemini/apply-review", json={"raw_text": gemini_reply, "dry_run": True}).json()
    assert dry["approved_count"] == 1 and dry["merged_count"] == 1 and dry["rejected_count"] == 1 and dry["kept_count"] == 1
    assert db.get_item(id_app)["status"] == "pending_review"

    # 正式应用
    res = client.post("/api/v1/admin/gemini/apply-review", json={"raw_text": gemini_reply, "dry_run": False, "refresh_static": True}).json()
    assert res["errors"] == []
    assert db.get_item(id_app)["status"] == "owed"
    assert db.get_item(id_app)["work_title"] == "猫中毒"
    assert db.get_item(id_mrg) is None
    assert db.get_item(id_target)["mention_count"] == 2
    assert db.get_item(id_rej)["status"] == "rejected"
    assert db.get_item(id_rej)["is_public"] is False
    assert db.get_item(id_keep)["status"] == "pending_review"
    assert "AI复审留审" in db.get_item(id_keep)["note"]
    assert (proj_root / "frontend" / "data" / "ledger_snapshot.json").exists()

    # 测试后台修改记账原因对应的 B 站链接与原话（支持直接粘贴完整 URL 自动拆解 BV/分P/秒数）
    m_id = db.get_item(id_app)["mentions"][0]["id"]
    upd_m = client.patch(
        f"/api/v1/admin/mentions/{m_id}",
        json={
            "bvid": "https://www.bilibili.com/video/BV1REMIND0002/?p=1&t=500",
            "pub_date": "2026-12-05",
            "quote": "修改后的原话链接",
        },
    )
    assert upd_m.status_code == 200
    patched_m = upd_m.json()["mentions"][0]
    assert patched_m["bvid"] == "BV1REMIND0002"
    assert patched_m["start_sec"] == 500.0
    assert patched_m["quote"] == "修改后的原话链接"
    assert len(patched_m["context_snapshot"]) >= 1


def test_miner_recall_upgrades(tmp_path: Path) -> None:
    """回归测试：确保补全中暴露的漏召回句式都能被挖掘器以 >=70 分召回."""
    corpus_path = tmp_path / "recall_corpus.db"
    ledger_path = tmp_path / "recall_ledger.db"
    conn = sqlite3.connect(str(corpus_path))
    conn.executescript(
        """
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bvid TEXT NOT NULL, page INTEGER NOT NULL DEFAULT 1,
            up_name TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', part_title TEXT NOT NULL DEFAULT '',
            pub_date TEXT NOT NULL, scene_type TEXT NOT NULL DEFAULT 'solo',
            is_visible INTEGER NOT NULL DEFAULT 1, extra_meta TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE subtitles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, up_name TEXT NOT NULL, bvid TEXT NOT NULL,
            page INTEGER NOT NULL DEFAULT 1, pub_date TEXT NOT NULL, start_sec REAL NOT NULL,
            end_sec REAL NOT NULL, content TEXT NOT NULL, content_fts TEXT NOT NULL DEFAULT '',
            scene_type TEXT NOT NULL DEFAULT 'solo', speaker_name TEXT NOT NULL DEFAULT '',
            is_visible INTEGER NOT NULL DEFAULT 1
        );
        CREATE VIRTUAL TABLE subtitles_fts USING fts5(
            content_fts, content='subtitles', content_rowid='id', tokenize='unicode61 remove_diacritics 0'
        );
        """
    )
    conn.execute(
        "INSERT INTO videos (bvid, page, up_name, title, pub_date) VALUES ('BV1RECALL0001', 1, '嘉然', '测试召回场', '2026-12-12')"
    )
    cases = [
        (100.0, "努力学习中会有钢琴回的，总之我都欠下来啦", "嘉然"),
        (300.0, "宝宝之前说好的机箱手办还没有拍给糖糖看", "嘉然"),
        (500.0, "等我大功告成，我将来吹给你们听", "嘉然"),
        (700.0, "然然之后还会 re 其他经典直播吗", "嘉然"),
        (900.0, "双人舞华尔兹下次一定安排上", "贝拉"),
        (1100.0, "下次如果要再唱的话，感觉可以把和声学一下", "乃琳"),
    ]
    noise_cases = [
        (1300.0, "今天随便聊聊双人舞", "贝拉"),
        (1500.0, "刚才给大家唱了一段", "乃琳"),
    ]
    for sec, txt, spk in cases + noise_cases:
        fts = tokenize_for_fts(txt)
        cur = conn.execute(
            "INSERT INTO subtitles (up_name, bvid, page, pub_date, start_sec, end_sec, content, content_fts, speaker_name) VALUES (?,?,?,?,?,?,?,?,?)",
            (spk, "BV1RECALL0001", 1, "2026-12-12", sec, sec + 4.0, txt, fts, spk),
        )
        conn.execute("INSERT INTO subtitles_fts(rowid, content_fts) VALUES (?, ?)", (cur.lastrowid, fts))
    conn.commit()
    conn.close()

    db = LedgerDB(ledger_path)
    res = mine_candidates(corpus_path, db, min_priority=70)
    assert res["inserted"] == len(cases)
    cands, total = db.list_candidates(limit=20)
    assert total == len(cases)
    assert all(c["priority_score"] >= 70 for c in cands)


def test_zero_ai_local_extractor_end_to_end(tmp_path: Path) -> None:
    """端到端测试：完全脱离 Gemini/LLM，纯本地规则完成 挖掘 -> 提取 -> 审校 -> 公开."""
    from zhijiang_ledger.auto_reviewer import auto_review_items
    from zhijiang_ledger.local_extractor import extract_candidates_locally

    corpus_path = tmp_path / "zero_ai_corpus.db"
    ledger_path = tmp_path / "zero_ai_ledger.db"
    conn = sqlite3.connect(str(corpus_path))
    conn.executescript(
        """
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bvid TEXT NOT NULL, page INTEGER NOT NULL DEFAULT 1,
            up_name TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', part_title TEXT NOT NULL DEFAULT '',
            pub_date TEXT NOT NULL, scene_type TEXT NOT NULL DEFAULT 'solo',
            is_visible INTEGER NOT NULL DEFAULT 1, extra_meta TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE subtitles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, up_name TEXT NOT NULL, bvid TEXT NOT NULL,
            page INTEGER NOT NULL DEFAULT 1, pub_date TEXT NOT NULL, start_sec REAL NOT NULL,
            end_sec REAL NOT NULL, content TEXT NOT NULL, content_fts TEXT NOT NULL DEFAULT '',
            scene_type TEXT NOT NULL DEFAULT 'solo', speaker_name TEXT NOT NULL DEFAULT '',
            is_visible INTEGER NOT NULL DEFAULT 1
        );
        CREATE VIRTUAL TABLE subtitles_fts USING fts5(
            content_fts, content='subtitles', content_rowid='id', tokenize='unicode61 remove_diacritics 0'
        );
        """
    )
    conn.execute(
        "INSERT INTO videos (bvid, page, up_name, title, pub_date) VALUES ('BV1ZEROAI0001', 1, '嘉然', '零AI测试场', '2026-12-15')"
    )
    subs = [
        # 1. 明确书名号歌曲 + 记账 -> 应提取并自动公开
        (100.0, "这首《晴天》可以先记账下次唱", "嘉然"),
        # 2. 明确主题回 + 欠下来 -> 应提取为 stream_plan 并自动公开
        (300.0, "努力学习中会有钢琴回的，总之我都欠下来啦", "嘉然"),
        # 3. 拒绝记账 -> 必须被拦截跳过
        (500.0, "我不准你们记账《晴天》啊，别记账", "嘉然"),
        # 4. 空泛无具体事项 -> 必须被跳过，不污染待审队列
        (700.0, "这波记账了记账了，回头再说吧", "嘉然"),
    ]
    for sec, txt, spk in subs:
        fts = tokenize_for_fts(txt)
        cur = conn.execute(
            "INSERT INTO subtitles (up_name, bvid, page, pub_date, start_sec, end_sec, content, content_fts, speaker_name) VALUES (?,?,?,?,?,?,?,?,?)",
            (spk, "BV1ZEROAI0001", 1, "2026-12-15", sec, sec + 4.0, txt, fts, spk),
        )
        conn.execute("INSERT INTO subtitles_fts(rowid, content_fts) VALUES (?, ?)", (cur.lastrowid, fts))
    conn.commit()
    conn.close()

    db = LedgerDB(ledger_path)
    mine_candidates(corpus_path, db, min_priority=70)
    ext = extract_candidates_locally(db, min_priority=70)
    assert ext["extracted_count"] == 2
    assert ext["skipped_count"] >= 2

    rev = auto_review_items(db, corpus_path, auto_match_fulfillments=False)
    assert rev["auto_approved_count"] == 2
    assert rev["kept_for_human_count"] == 0

    pub_items, total = db.query_items(public_only=True, limit=20)
    titles = {it["work_title"] for it in pub_items}
    assert total == 2
    assert "晴天" in titles and "钢琴回" in titles


def test_openai_compatible_llm_extractor(tmp_path: Path, monkeypatch) -> None:
    """单元测试：验证 DeepSeek / OpenAI 兼容直连提取器的稀疏输出回填与幂等入库."""
    from zhijiang_ledger import llm_extractor

    corpus_path = tmp_path / "llm_corpus.db"
    ledger_path = tmp_path / "llm_ledger.db"
    _create_mock_corpus(corpus_path)
    db = LedgerDB(ledger_path)
    mine_candidates(corpus_path, db, min_priority=70)
    cands, _ = db.list_candidates(status="pending", min_priority=70, limit=10)
    target_cid = cands[0]["id"]

    def fake_chat(**kwargs):
        assert kwargs["model"] == "deepseek-chat"
        return json.dumps(
            [
                {
                    "candidate_id": target_cid,
                    "record_kind": "promise",
                    "members": ["乃琳"],
                    "category": "song",
                    "work_title": "Lonely Christmas",
                    "promise_strength": "firm",
                    "mention_type": "origin",
                    "quote": "可以先记账",
                    "summary": "答应唱粤语版《Lonely Christmas》",
                    "confidence": 0.95,
                }
            ],
            ensure_ascii=False,
        )

    monkeypatch.setattr(llm_extractor, "call_openai_compatible_chat", fake_chat)
    res = llm_extractor.extract_candidates_via_llm(
        db,
        api_key="sk-test",
        base_url="https://api.deepseek.com/v1",
        model="deepseek-chat",
        min_priority=70,
        batch_size=10,
    )
    assert res["api_calls"] == 1
    assert res["valid_promises"] == 1
    assert res["created_items"] == 1
    assert res["rejected_count"] == len(cands) - 1
    assert res["errors"] == []
    _, remaining = db.list_candidates(status="pending", min_priority=70, limit=10)
    assert remaining == 0


def test_admin_llm_config_and_local_extract_routes(tmp_path: Path, monkeypatch) -> None:
    """单元测试：验证重构后的 /debug 与 LLM 配置/连通测试/零AI本地提取接口."""
    from backend.routers import admin as admin_mod

    corpus_path = tmp_path / "admin_llm_corpus.db"
    ledger_path = tmp_path / "admin_llm_ledger.db"
    proj_root = tmp_path / "proj"
    (proj_root / "frontend" / "data").mkdir(parents=True, exist_ok=True)
    _create_mock_corpus(corpus_path)

    base_cfg = load_config()
    cfg = LedgerConfig(
        project_root=proj_root,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=tmp_path / "exports",
        imports_dir=tmp_path / "imports",
        enable_admin=True,
        meta=base_cfg.meta,
    )
    app = create_app(enable_admin=True, anti_scrape=False, serve_frontend=False, cfg=cfg)
    client = TestClient(app)

    # 1. /debug 页面可用且包含新版三栏结构
    dbg = client.get("/debug")
    assert dbg.status_code == 200
    assert "模型与云端设置" in dbg.text
    assert "DeepSeek" in dbg.text

    # 2. 保存与读取 LLM 配置（写入 .env 且脱敏）
    r_save = client.post(
        "/api/v1/admin/llm/config",
        json={"api_key": "sk-1234567890abcdef", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    )
    assert r_save.status_code == 200
    body = r_save.json()
    assert body["configured"] is True
    assert "****" in body["api_key_masked"]
    assert "sk-1234567890abcdef" not in body["api_key_masked"]
    assert (proj_root / ".env").exists()

    # 3. 连通性测试（mock）
    monkeypatch.setattr(admin_mod, "call_openai_compatible_chat", lambda **kw: "OK")
    r_test = client.post("/api/v1/admin/llm/test", json={})
    assert r_test.status_code == 200
    assert r_test.json()["reply"] == "OK"

    # 4. 清空 Key 切回零 AI 模式 + 调用 /extract/local
    r_clr = client.post("/api/v1/admin/llm/config", json={"clear_key": True})
    assert r_clr.status_code == 200 and r_clr.json()["configured"] is False

    r_loc = client.post("/api/v1/admin/extract/local", json={"dry_run": True})
    assert r_loc.status_code == 200
    assert "scanned_pending" in r_loc.json()


def test_public_announcements_endpoint_and_frontend(tmp_path: Path, monkeypatch) -> None:
    proj_root = tmp_path / "proj"
    (proj_root / "config").mkdir(parents=True, exist_ok=True)
    ann_file = proj_root / "config" / "announcements.json"
    ann_file.write_text(
        json.dumps(
            {
                "items": [
                    {"id": "1", "tag": "普通", "level": "info", "date": "2026-12-10", "pinned": False, "active": True, "content": "普通动态"},
                    {"id": "2", "tag": "置顶", "level": "warn", "date": "2026-12-01", "pinned": True, "active": True, "content": "置顶公告"},
                    {"id": "3", "tag": "隐藏", "level": "change", "date": "2026-12-15", "pinned": True, "active": False, "content": "已下线"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    base_cfg = load_config()
    monkeypatch.setenv("LEDGER_ANNOUNCEMENTS_PATH", str(ann_file))
    cfg = LedgerConfig(
        project_root=base_cfg.project_root,
        corpus_db_path=tmp_path / "missing_corpus.db",
        ledger_db_path=tmp_path / "ledger.db",
        exports_dir=tmp_path / "exports",
        imports_dir=tmp_path / "imports",
        enable_admin=False,
        meta=base_cfg.meta,
    )
    app = create_app(enable_admin=False, anti_scrape=False, serve_frontend=True, cfg=cfg)
    client = TestClient(app)

    r_ann = client.get("/api/v1/announcements")
    assert r_ann.status_code == 200
    items = r_ann.json()["items"]
    assert [x["id"] for x in items] == ["2", "1"]

    r_boot = client.get("/api/v1/bootstrap")
    assert r_boot.status_code == 200
    boot_json = r_boot.json()
    assert len(boot_json["announcements"]) == 2
    assert boot_json["stats"]["announcements"][0]["id"] == "2"

    r_stats = client.get("/api/v1/stats")
    assert r_stats.status_code == 200
    assert len(r_stats.json()["announcements"]) == 2

    r_html = client.get("/")
    assert r_html.status_code == 200
    assert "announcementCard" in r_html.text

    # 管理后台接口与 /debug 控制台
    admin_app = create_app(enable_admin=True, anti_scrape=False, serve_frontend=False, cfg=cfg)
    admin_client = TestClient(admin_app)
    r_dbg = admin_client.get("/debug")
    assert r_dbg.status_code == 200
    assert "站点公告与更新动态管理" in r_dbg.text

    r_get_admin = admin_client.get("/api/v1/admin/announcements")
    assert r_get_admin.status_code == 200
    assert len(r_get_admin.json()["items"]) == 3  # 含未生效项

    r_put_admin = admin_client.put(
        "/api/v1/admin/announcements",
        json={
            "items": [
                {"id": "new-1", "tag": "新公告", "level": "change", "date": "2026-12-15", "pinned": True, "active": True, "content": "后台保存测试"}
            ]
        },
    )
    assert r_put_admin.status_code == 200
    assert r_put_admin.json()["saved"] is True
    assert client.get("/api/v1/announcements").json()["items"][0]["content"] == "后台保存测试"


def test_unscanned_videos_same_day_and_backfill(tmp_path: Path) -> None:
    """回归测试：同日新入库多场次（pub_date 相同）与补录老场次都能被准确计入未扫场次并在增量更新中扫描."""
    corpus_path = tmp_path / "mock_corpus.db"
    ledger_path = tmp_path / "ledger.db"
    exports_dir = tmp_path / "exports"
    proj_root = tmp_path / "proj"
    (proj_root / "frontend" / "data").mkdir(parents=True, exist_ok=True)
    _create_mock_corpus(corpus_path)

    base_cfg = load_config()
    cfg = LedgerConfig(
        project_root=proj_root,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=exports_dir,
        imports_dir=tmp_path / "imports",
        enable_admin=True,
        meta=base_cfg.meta,
    )
    app = create_app(enable_admin=True, anti_scrape=False, serve_frontend=False, cfg=cfg)
    client = TestClient(app)

    # 初始未扫 3 场
    ov0 = client.get("/api/v1/admin/sync-overview").json()
    assert ov0["unscanned_videos_count"] == 3

    # 首次全量更新后未扫归 0
    upd0 = client.post(
        "/api/v1/admin/one-click-update",
        json={"incremental": False, "min_priority": 70, "run_export_batches": False},
    ).json()
    assert upd0["ok"] is True
    ov1 = client.get("/api/v1/admin/sync-overview").json()
    assert ov1["unscanned_videos_count"] == 0

    # 1. 同日（2026-12-10，与最新 pub_date 相同）新入库 2 场：1 场有触发词、1 场无触发词
    # 2. 补录 1 场更早日期（2025-03-15）的老场次（含触发词）
    cconn = sqlite3.connect(str(corpus_path))
    cconn.executemany(
        "INSERT INTO videos (bvid, page, up_name, title, part_title, pub_date, scene_type, is_visible, extra_meta) VALUES (?,?,?,?,?,?,?,?,?)",
        [
            ("BV1SAMEDAY01", 1, "嘉然", "2026-12-10 同日新场一", "", "2026-12-10", "solo", 1, "{}"),
            ("BV1SAMEDAY02", 1, "贝拉", "2026-12-10 同日新场二（无欠账）", "", "2026-12-10", "solo", 1, "{}"),
            ("BV1BACKFILL1", 1, "乃琳", "2025-03-15 补录老场次", "", "2025-03-15", "solo", 1, "{}"),
        ],
    )
    new_subs = [
        ("嘉然", "BV1SAMEDAY01", 1, "2026-12-10", 120.0, 124.0, "这首《晴天》先记账下次唱", "嘉然"),
        ("贝拉", "BV1SAMEDAY02", 1, "2026-12-10", 200.0, 204.0, "今天天气真不错呀", "贝拉"),
        ("乃琳", "BV1BACKFILL1", 1, "2025-03-15", 300.0, 304.0, "这首《红豆》也先记账下次唱", "乃琳"),
    ]
    for up, bv, pg, dt, s, e, txt, spk in new_subs:
        fts = tokenize_for_fts(txt)
        cur = cconn.execute(
            "INSERT INTO subtitles (up_name, bvid, page, pub_date, start_sec, end_sec, content, content_fts, speaker_name) VALUES (?,?,?,?,?,?,?,?,?)",
            (up, bv, pg, dt, s, e, txt, fts, spk),
        )
        cconn.execute("INSERT INTO subtitles_fts(rowid, content_fts) VALUES (?, ?)", (cur.lastrowid, fts))
    cconn.commit()
    cconn.close()

    # 必须准确识别出 3 场未扫（不再因为 pub_date <= latest_cand_date 而显示 0 场）
    ov2 = client.get("/api/v1/admin/sync-overview").json()
    assert ov2["unscanned_videos_count"] == 3

    # 一键增量更新应精准扫描这 3 场（包含同日新场与补录老场），召回 2 条候选，且无命中场次也记为已扫
    upd1 = client.post(
        "/api/v1/admin/one-click-update",
        json={"incremental": True, "min_priority": 70, "run_export_batches": False},
    ).json()
    assert upd1["ok"] is True
    assert upd1["mine"]["scanned_videos"] == 3
    assert upd1["mine"]["inserted"] == 2

    ov3 = client.get("/api/v1/admin/sync-overview").json()
    assert ov3["unscanned_videos_count"] == 0


def test_deleted_fulfillment_clues_never_reappear_on_update(tmp_path: Path) -> None:
    """回归测试：人工删除的还债线索写入黑名单，后续再次自动匹配或一键更新绝不会重新冒出来."""
    corpus_path = tmp_path / "mock_corpus.db"
    ledger_path = tmp_path / "ledger.db"
    proj_root = tmp_path / "proj"
    (proj_root / "frontend" / "data").mkdir(parents=True, exist_ok=True)
    _create_mock_corpus(corpus_path)

    base_cfg = load_config()
    cfg = LedgerConfig(
        project_root=proj_root,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=tmp_path / "exports",
        imports_dir=tmp_path / "imports",
        enable_admin=True,
        meta=base_cfg.meta,
    )
    db = LedgerDB(ledger_path)
    iid, _ = db.create_or_merge_item(
        members=["乃琳"],
        category="song",
        work_title="Lonely Christmas",
        status="owed",
        summary="粉丝点歌粤语版《Lonely Christmas》",
        confidence=0.95,
        mention={
            "bvid": "BV1PROMISE001",
            "page": 1,
            "start_sec": 1937.0,
            "pub_date": "2026-12-02",
            "quote": "可以先记账",
        },
    )

    app = create_app(enable_admin=True, anti_scrape=False, serve_frontend=False, cfg=cfg)
    client = TestClient(app)

    # 1. 首次自动匹配应挂出未确认线索
    m1 = client.post("/api/v1/admin/match-fulfillments").json()
    assert m1["corpus_clues_added"] >= 1
    item_before = db.get_item(iid, include_unverified_fulfillments=True)
    assert item_before["unverified_fulfillment_count"] >= 1

    # 2. 人工逐条删除这些线索
    for f in item_before["fulfillments"]:
        rd = client.delete(f"/api/v1/admin/fulfillments/{f['id']}")
        assert rd.status_code == 200
    assert db.get_item(iid, include_unverified_fulfillments=True)["unverified_fulfillment_count"] == 0

    # 3. 再次运行自动匹配 & 一键更新 -> 绝不重新挂回已删线索
    m2 = client.post("/api/v1/admin/match-fulfillments").json()
    assert m2["corpus_clues_added"] == 0
    upd = client.post(
        "/api/v1/admin/one-click-update",
        json={"incremental": True, "run_export_batches": False, "run_export_static": False},
    ).json()
    assert upd["ok"] is True
    assert db.get_item(iid, include_unverified_fulfillments=True)["unverified_fulfillment_count"] == 0

    # 4. 若后续人工主动手动补录同一条成果，仍可正常添加
    rm = client.post(
        f"/api/v1/admin/items/{iid}/fulfillments",
        json={
            "fulfill_type": "live_replay",
            "bvid": "BV1FULFILL003",
            "page": 1,
            "start_sec": 800.0,
            "title": "人工补录",
            "pub_date": "2026-12-10",
            "verified": True,
            "mark_fulfilled": True,
        },
    )
    assert rm.status_code == 200
    assert len(db.get_item(iid)["fulfillments"]) == 1


def test_one_click_update_with_newly_mined_candidates(tmp_path: Path) -> None:
    """回归测试：增量挖掘产出新候选时，one-click-update 应正常返回候选详情而不报 500."""
    corpus_path = tmp_path / "mock_corpus.db"
    ledger_path = tmp_path / "ledger.db"
    _create_mock_corpus(corpus_path)

    db = LedgerDB(ledger_path)
    cfg = LedgerConfig(
        project_root=tmp_path,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=tmp_path / "exports",
        imports_dir=tmp_path / "imports",
        enable_admin=True,
        llm_api_key="",
        meta=load_config().meta,
    )
    app = create_app(enable_admin=True, anti_scrape=False, serve_frontend=False, cfg=cfg)
    client = TestClient(app)

    resp = client.post(
        "/api/v1/admin/one-click-update",
        json={"incremental": True, "run_export_batches": False, "run_export_static": False},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["mine"]["inserted"] >= 1
    inserted = data["mine"]["inserted_candidates"]
    assert len(inserted) >= 1
    assert any(c.get("quote") for c in inserted)
    assert any(isinstance(c.get("keywords"), list) and len(c["keywords"]) > 0 for c in inserted)


def test_miner_and_llm_window_long_gap_and_incremental_threshold(tmp_path: Path, monkeypatch) -> None:
    """回归测试：
    1. 提问与答应相隔 ~53 秒（翻唱 -> 再唱 / 一定要唱 / 记得提醒我）应合并成同一候选并保留完整上下文；
    2. 歌名在命中句前 10 行（能不能录 / 提前录）时，发给 LLM 的紧凑片段应保留歌名；
    3. 增量一键更新直连 LLM 时，即使历史池有低分积压，本次新挖出的 70 分候选也应被 LLM 审核而不是静默跳过。
    """
    from zhijiang_ledger import llm_extractor
    from zhijiang_ledger.updater import run_one_click_update

    corpus_path = tmp_path / "xinyi_corpus.db"
    ledger_path = tmp_path / "xinyi_ledger.db"
    proj_root = tmp_path / "proj"
    (proj_root / "frontend" / "data").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(corpus_path))
    conn.executescript(
        """
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bvid TEXT NOT NULL, page INTEGER NOT NULL DEFAULT 1,
            up_name TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', part_title TEXT NOT NULL DEFAULT '',
            pub_date TEXT NOT NULL, scene_type TEXT NOT NULL DEFAULT 'solo',
            is_visible INTEGER NOT NULL DEFAULT 1, extra_meta TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE subtitles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, up_name TEXT NOT NULL, bvid TEXT NOT NULL,
            page INTEGER NOT NULL DEFAULT 1, pub_date TEXT NOT NULL, start_sec REAL NOT NULL,
            end_sec REAL NOT NULL, content TEXT NOT NULL, content_fts TEXT NOT NULL DEFAULT '',
            scene_type TEXT NOT NULL DEFAULT 'solo', speaker_name TEXT NOT NULL DEFAULT '',
            is_visible INTEGER NOT NULL DEFAULT 1
        );
        CREATE VIRTUAL TABLE subtitles_fts USING fts5(
            content_fts, content='subtitles', content_rowid='id', tokenize='unicode61 remove_diacritics 0'
        );
        """
    )
    conn.executemany(
        "INSERT INTO videos (bvid, page, up_name, title, pub_date) VALUES (?,?,?,?,?)",
        [
            ("BV1OLD000001", 1, "心宜", "老场次", "2026-12-01"),
            ("BV1NEW000002", 1, "心宜", "新场次P1", "2026-12-18"),
            ("BV1NEW000002", 2, "心宜", "新场次P2", "2026-12-18"),
        ],
    )
    subs = [
        # 老场次：1 条 70 分翻唱作为历史积压
        ("心宜", "BV1OLD000001", 1, "2026-12-01", 100.0, 103.0, "随便聊聊翻唱", "心宜"),
        # 新场次 P1：歌名在触发句前 10 行（能不能录 + 提前录）
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1954.0, 1956.0, "Stranger Than Heaven", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1958.0, 1960.0, "哇", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1962.0, 1964.0, "哇真好听啊", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1964.0, 1966.0, "这首歌确实很好听", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1966.0, 1968.0, "哇呀哇呀", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1968.0, 1970.0, "欢迎前往各大音乐平台收听", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1970.0, 1972.0, "哎呀好听好听1", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1972.0, 1974.0, "哎呀好听好听2", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1974.0, 1976.0, "哎呀好听好听3", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1976.0, 1977.0, "哎呀好听好听4", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1977.0, 1979.0, "等下去问一下驼子能不能录啊", "心宜"),
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 1984.0, 1988.0, "只能提前录了看下下个月能不能混", "心宜"),
        # 新场次 P1 另有一条纯 70 分候选，验证增量 LLM 会审到 70 分新候选
        ("心宜", "BV1NEW000002", 1, "2026-12-18", 2700.0, 2703.0, "翻唱也算吧", "心宜"),
        # 新场次 P2：翻唱与再唱相隔 53 秒 + 一定要唱 + 记得提醒我
        ("心宜", "BV1NEW000002", 2, "2026-12-18", 2267.16, 2270.0, "宜宝能翻唱阿牛老师这首歌吗", "心宜"),
        ("心宜", "BV1NEW000002", 2, "2026-12-18", 2320.27, 2324.0, "那我们等到牛年再唱happy new year你最牛", "心宜"),
        ("心宜", "BV1NEW000002", 2, "2026-12-18", 2340.75, 2343.0, "那一定要唱哦好哦好哦", "心宜"),
        ("心宜", "BV1NEW000002", 2, "2026-12-18", 2354.51, 2357.0, "记得提醒我哦我记性好差的", "心宜"),
    ]
    for up, bv, pg, dt, s, e, txt, spk in subs:
        fts = tokenize_for_fts(txt)
        cur = conn.execute(
            "INSERT INTO subtitles (up_name, bvid, page, pub_date, start_sec, end_sec, content, content_fts, speaker_name) VALUES (?,?,?,?,?,?,?,?,?)",
            (up, bv, pg, dt, s, e, txt, fts, spk),
        )
        conn.execute("INSERT INTO subtitles_fts(rowid, content_fts) VALUES (?, ?)", (cur.lastrowid, fts))
    conn.commit()
    conn.close()

    db = LedgerDB(ledger_path)
    # 先只挖老场次，制造历史 70 分 pending 积压
    mine_candidates(corpus_path, db, target_videos=[("BV1OLD000001", 1)], min_priority=70)
    old_cands, _ = db.list_candidates(status="pending", min_priority=70, limit=10)
    assert len(old_cands) == 1
    old_cid = old_cands[0]["id"]

    seen_prompts: list[str] = []

    def fake_chat(**kwargs):
        seen_prompts.append(kwargs["user_prompt"])
        return "[]"

    monkeypatch.setattr(llm_extractor, "call_openai_compatible_chat", fake_chat)

    cfg = LedgerConfig(
        project_root=proj_root,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=tmp_path / "exports",
        imports_dir=tmp_path / "imports",
        enable_admin=True,
        llm_api_key="sk-test",
        llm_model="deepseek-chat",
        meta=load_config().meta,
    )
    res = run_one_click_update(
        db,
        cfg,
        incremental=True,
        min_priority=70,
        run_export_batches=False,
        run_export_static=False,
    )
    assert res["ok"] is True
    assert res["mine"]["inserted"] == 3
    # 本次增量新增的 3 条（含 70 分候选）都应送给 LLM，且不能把老场次历史 70 分积压夹带进来
    assert res["local_extract"]["api_calls"] == 1
    assert res["local_extract"]["scanned_pending"] == 3
    assert len(seen_prompts) == 1
    prompt_body = seen_prompts[0]
    assert f"#{old_cid} |" not in prompt_body
    assert "Stranger Than Heaven" in prompt_body
    assert "记得提醒我哦" in prompt_body
    assert "翻唱也算吧" in prompt_body










