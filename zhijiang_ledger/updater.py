"""枝江记账本「一键增量更新 & 全库健康巡检」统一流水线.

供本地后端运维台（/debug -> POST /api/v1/admin/one-click-update）、
CLI（python run.py update-all / audit-health）以及双保险批处理脚本（一键更新枝江记账本.bat）共同调用。

安全约束：
- 对《枝江数据库》始终严格只读（mode=ro + PRAGMA query_only=ON）；
- 所有写操作仅发生在独立的 ledger.db 与 frontend/data/ledger_snapshot.json。
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .auto_reviewer import _title_similarity, auto_review_items, resolve_bvid_redirects
from .config import PUBLIC_STATUSES, LedgerConfig
from .db import LedgerDB, now_iso
from .gemini_bridge import export_gemini_batches
from .llm_extractor import extract_candidates_via_llm
from .local_extractor import extract_candidates_locally
from .matcher import match_fulfillments_from_corpus
from .miner import fetch_subtitle_context, mine_candidates, open_corpus_readonly


def backfill_missing_contexts(
    ledger_db: LedgerDB,
    corpus_db_path: Optional[Path],
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """补齐缺失的字幕上下文快照，并修正 rejected 条目的公开标记."""
    repaired_rejected = 0
    with ledger_db.connect() as conn:
        if not dry_run:
            cur = conn.execute(
                "UPDATE ledger_items SET is_public = 0, updated_at = ? WHERE status = 'rejected' AND is_public = 1",
                (now_iso(),),
            )
            repaired_rejected = int(cur.rowcount)
        else:
            repaired_rejected = int(
                conn.execute(
                    "SELECT COUNT(*) FROM ledger_items WHERE status = 'rejected' AND is_public = 1"
                ).fetchone()[0]
            )

    checked_mentions = 0
    backfilled_mentions = 0
    if corpus_db_path and corpus_db_path.exists():
        with ledger_db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, bvid, page, start_sec, context_snapshot
                FROM ledger_mentions
                WHERE bvid != '' AND (context_snapshot IS NULL OR context_snapshot = '' OR context_snapshot = '[]')
                """
            ).fetchall()
        checked_mentions = len(rows)
        if rows and not dry_run:
            with ledger_db.connect() as conn:
                for r in rows:
                    ctx = fetch_subtitle_context(
                        corpus_db_path,
                        r["bvid"],
                        int(r["page"] or 1),
                        float(r["start_sec"] or 0.0),
                    )
                    if ctx:
                        conn.execute(
                            "UPDATE ledger_mentions SET context_snapshot = ? WHERE id = ?",
                            (json.dumps(ctx, ensure_ascii=False), int(r["id"])),
                        )
                        backfilled_mentions += 1

    return {
        "checked_mentions": checked_mentions,
        "backfilled_mentions": backfilled_mentions,
        "repaired_rejected_flags": repaired_rejected,
    }


def audit_ledger_health(
    ledger_db: LedgerDB,
    corpus_db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """对所有公开账目执行完整性体检：确保每条账目有记账原因、原话凭证、上下文与合法还债记录."""
    pub_items, total_public = ledger_db.query_items(public_only=True, limit=5000)

    missing_mentions: List[Dict[str, Any]] = []
    missing_summary: List[Dict[str, Any]] = []
    missing_context: List[Dict[str, Any]] = []
    fulfilled_without_proof: List[Dict[str, Any]] = []
    date_anomalies: List[Dict[str, Any]] = []
    possible_duplicates: List[Dict[str, Any]] = []

    by_member: Dict[str, List[Dict[str, Any]]] = {}

    for it in pub_items:
        iid = int(it["id"])
        title = it.get("work_title") or ""
        members_key = it.get("members_key") or ""
        mentions = it.get("mentions") or []
        fulfillments = [f for f in (it.get("fulfillments") or []) if f.get("verified")]

        if not mentions:
            missing_mentions.append({"id": iid, "members": members_key, "title": title})
        else:
            for m in mentions:
                if not (m.get("context_snapshot") or []):
                    missing_context.append(
                        {"id": iid, "mention_id": m.get("id"), "bvid": m.get("bvid"), "title": title}
                    )

        if not (it.get("summary") or "").strip():
            missing_summary.append({"id": iid, "members": members_key, "title": title})

        if it.get("status") in ("fulfilled", "partial") and not fulfillments:
            fulfilled_without_proof.append(
                {"id": iid, "status": it.get("status"), "members": members_key, "title": title}
            )

        pdate = (it.get("first_promised_date") or "")[:10]
        for f in fulfillments:
            fdate = (f.get("pub_date") or "")[:10]
            if pdate and fdate and fdate < pdate:
                date_anomalies.append(
                    {
                        "id": iid,
                        "title": title,
                        "promised_date": pdate,
                        "fulfill_date": fdate,
                        "bvid": f.get("bvid"),
                    }
                )

        by_member.setdefault(members_key, []).append(it)

    for mkey, group in by_member.items():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                sim = _title_similarity(a.get("work_title", ""), b.get("work_title", ""))
                if sim >= 0.90:
                    possible_duplicates.append(
                        {
                            "members": mkey,
                            "a": {"id": a["id"], "title": a["work_title"], "status": a["status"]},
                            "b": {"id": b["id"], "title": b["work_title"], "status": b["status"]},
                            "similarity": round(sim, 3),
                        }
                    )

    with ledger_db.connect() as conn:
        rejected_still_public = int(
            conn.execute(
                "SELECT COUNT(*) FROM ledger_items WHERE status = 'rejected' AND is_public = 1"
            ).fetchone()[0]
        )

    issues_count = (
        len(missing_mentions)
        + len(missing_summary)
        + len(missing_context)
        + len(fulfilled_without_proof)
        + len(date_anomalies)
        + len(possible_duplicates)
        + rejected_still_public
    )

    return {
        "healthy": issues_count == 0,
        "total_public": total_public,
        "issues_count": issues_count,
        "summary": {
            "missing_mentions": len(missing_mentions),
            "missing_summary": len(missing_summary),
            "missing_context": len(missing_context),
            "fulfilled_without_proof": len(fulfilled_without_proof),
            "date_anomalies": len(date_anomalies),
            "possible_duplicates": len(possible_duplicates),
            "rejected_still_public": rejected_still_public,
        },
        "details": {
            "missing_mentions": missing_mentions[:20],
            "missing_summary": missing_summary[:20],
            "missing_context": missing_context[:20],
            "fulfilled_without_proof": fulfilled_without_proof[:20],
            "date_anomalies": date_anomalies[:20],
            "possible_duplicates": possible_duplicates[:20],
        },
        "checked_at": now_iso(),
    }


def _ensure_scanned_videos_bootstrapped(
    ledger_db: LedgerDB,
    cconn: sqlite3.Connection,
) -> set[Tuple[str, int]]:
    """首次升级到 scanned_videos 表时，基于历史候选记录平滑初始化已扫集合（保留新入库与同日未扫场次）."""
    scanned = ledger_db.get_scanned_video_keys()
    if scanned:
        return scanned

    with ledger_db.connect() as lconn:
        row = lconn.execute(
            "SELECT MAX(created_at) AS mx_c, MAX(pub_date) AS mx_p, COUNT(*) AS cnt FROM candidates"
        ).fetchone()
        cand_count = int(row["cnt"] or 0) if row else 0
        if cand_count == 0:
            return set()
        mx_created = (row["mx_c"] or "").strip()
        mx_pub = (row["mx_p"] or "").strip()
        cand_vps = {
            (str(r["bvid"]), int(r["page"]))
            for r in lconn.execute("SELECT DISTINCT bvid, page FROM candidates").fetchall()
        }

    vcols = {r[1] for r in cconn.execute("PRAGMA table_info(videos)").fetchall()}
    has_created_at = "created_at" in vcols
    if has_created_at and mx_created:
        vrows = cconn.execute(
            "SELECT bvid, page, pub_date, created_at FROM videos WHERE is_visible = 1"
        ).fetchall()
        seed = [
            (str(r["bvid"]), int(r["page"]), r["pub_date"] or "")
            for r in vrows
            if (str(r["bvid"]), int(r["page"])) in cand_vps
            or ((r["created_at"] or "").strip() != "" and (r["created_at"] or "").strip() <= mx_created)
        ]
    else:
        vrows = cconn.execute(
            "SELECT bvid, page, pub_date FROM videos WHERE is_visible = 1"
        ).fetchall()
        seed = [
            (str(r["bvid"]), int(r["page"]), r["pub_date"] or "")
            for r in vrows
            if (str(r["bvid"]), int(r["page"])) in cand_vps
            or (mx_pub != "" and (r["pub_date"] or "") < mx_pub)
        ]

    if seed:
        ledger_db.record_scanned_videos(seed)
        return {(bv, pg) for bv, pg, _ in seed}
    return set()


def _list_unscanned_videos(
    ledger_db: LedgerDB,
    cconn: sqlite3.Connection,
) -> List[Tuple[str, int, str]]:
    """返回《枝江数据库》中所有尚未被记账本扫描过的可见场次 (bvid, page, pub_date)."""
    scanned = _ensure_scanned_videos_bootstrapped(ledger_db, cconn)
    vrows = cconn.execute(
        "SELECT bvid, page, pub_date FROM videos WHERE is_visible = 1"
    ).fetchall()
    return [
        (str(r["bvid"]), int(r["page"]), r["pub_date"] or "")
        for r in vrows
        if (str(r["bvid"]), int(r["page"])) not in scanned
    ]


def get_sync_overview(
    ledger_db: LedgerDB,
    cfg: LedgerConfig,
) -> Dict[str, Any]:
    """返回《枝江数据库》与《枝江记账本》之间的实时同步状态与健康指标（供 /debug 首屏展示）."""
    corpus_available = cfg.corpus_db_path.exists()
    corpus_videos_total = 0
    corpus_latest_date = ""
    unscanned_videos_count = 0

    with ledger_db.connect() as conn:
        row = conn.execute("SELECT MAX(pub_date) AS mx, COUNT(*) AS cnt FROM candidates").fetchone()
        latest_cand_date = (row["mx"] or "") if row else ""
        pending_high_cands = int(
            conn.execute(
                "SELECT COUNT(*) FROM candidates WHERE extract_status = 'pending' AND priority_score >= 75"
            ).fetchone()[0]
        )
        pending_review_items = int(
            conn.execute("SELECT COUNT(*) FROM ledger_items WHERE status = 'pending_review'").fetchone()[0]
        )
        unverified_fulfillments = int(
            conn.execute("SELECT COUNT(*) FROM ledger_fulfillments WHERE verified = 0").fetchone()[0]
        )
        public_total = int(
            conn.execute(
                f"SELECT COUNT(*) FROM ledger_items WHERE is_public = 1 AND status IN ({','.join('?' for _ in PUBLIC_STATUSES)})",
                list(PUBLIC_STATUSES),
            ).fetchone()[0]
        )

    if corpus_available:
        cconn = open_corpus_readonly(cfg.corpus_db_path)
        try:
            vrow = cconn.execute(
                "SELECT COUNT(*) AS cnt, MAX(pub_date) AS mx FROM videos WHERE is_visible = 1"
            ).fetchone()
            corpus_videos_total = int(vrow["cnt"] or 0) if vrow else 0
            corpus_latest_date = (vrow["mx"] or "") if vrow else ""
            unscanned_videos_count = len(_list_unscanned_videos(ledger_db, cconn))
        finally:
            cconn.close()

    snapshot_path = cfg.project_root / "frontend" / "data" / "ledger_snapshot.json"
    snapshot_exists = snapshot_path.exists()
    snapshot_generated_at = ""
    snapshot_total = 0
    if snapshot_exists:
        try:
            snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
            snapshot_generated_at = snap.get("generated_at", "")
            snapshot_total = int(snap.get("total", 0))
        except Exception:
            pass

    health = audit_ledger_health(ledger_db, cfg.corpus_db_path)

    return {
        "corpus_available": corpus_available,
        "corpus_db_path": str(cfg.corpus_db_path),
        "corpus_videos_total": corpus_videos_total,
        "corpus_latest_date": corpus_latest_date,
        "ledger_latest_candidate_date": latest_cand_date,
        "unscanned_videos_count": unscanned_videos_count,
        "pending_high_candidates": pending_high_cands,
        "pending_review_items": pending_review_items,
        "unverified_fulfillments": unverified_fulfillments,
        "public_total": public_total,
        "snapshot_exists": snapshot_exists,
        "snapshot_generated_at": snapshot_generated_at,
        "snapshot_total": snapshot_total,
        "snapshot_in_sync": snapshot_exists and snapshot_total == public_total,
        "health": health,
    }


def _compute_incremental_since(ledger_db: LedgerDB, overlap_days: int = 3) -> Optional[str]:
    with ledger_db.connect() as conn:
        row = conn.execute("SELECT MAX(pub_date) AS mx FROM candidates").fetchone()
    latest = (row["mx"] or "")[:10] if row else ""
    if not latest or len(latest) < 10:
        return None
    try:
        dt = date.fromisoformat(latest) - timedelta(days=max(0, int(overlap_days)))
        return dt.isoformat()
    except Exception:
        return latest


def run_one_click_update(
    ledger_db: LedgerDB,
    cfg: LedgerConfig,
    *,
    incremental: bool = True,
    since_date: Optional[str] = None,
    min_priority: int = 70,
    export_batch_size: int = 25,
    export_max_batches: int = 5,
    approve_min_conf: float = 0.85,
    run_mine: bool = True,
    run_local_extract: bool = True,
    run_match: bool = True,
    run_auto_review: bool = True,
    run_export_batches: bool = False,
    run_export_static: bool = True,
) -> Dict[str, Any]:
    """一键增量更新总控流水线（零 AI 独立运行）：挖掘新场次 -> 本地规则提取 -> 换源/上下文补齐 -> 还债匹配 & 自动审校 -> 刷新静态快照 -> 健康巡检."""
    t0 = time.perf_counter()
    steps: List[Dict[str, Any]] = []
    corpus_ok = cfg.corpus_db_path.exists()

    # Step 1: 增量挖掘字幕库新场次
    max_cand_id_before = ledger_db.get_max_candidate_id()
    did_mine = False
    mine_res: Dict[str, Any] = {"skipped": True, "reason": "disabled or corpus unavailable"}
    if run_mine and corpus_ok:
        did_mine = True
        s0 = time.perf_counter()
        if since_date:
            mine_res = mine_candidates(
                cfg.corpus_db_path,
                ledger_db,
                since_date=since_date,
                min_priority=min_priority,
            )
            mine_res["effective_since"] = since_date
            mine_summary = f"范围 {since_date} 起，新增候选 {mine_res.get('inserted', 0)} 条（跳过已有 {mine_res.get('skipped_existing', 0)} 条）"
        elif incremental:
            cconn = open_corpus_readonly(cfg.corpus_db_path)
            try:
                unscanned = _list_unscanned_videos(ledger_db, cconn)
            finally:
                cconn.close()
            if unscanned:
                mine_res = mine_candidates(
                    cfg.corpus_db_path,
                    ledger_db,
                    target_videos=[(bv, pg) for bv, pg, _ in unscanned],
                    min_priority=min_priority,
                )
                mine_res["effective_since"] = f"{len(unscanned)} 场未扫视频"
                mine_summary = (
                    f"扫描 {len(unscanned)} 场未扫视频，新增候选 {mine_res.get('inserted', 0)} 条"
                    f"（跳过已有 {mine_res.get('skipped_existing', 0)} 条）"
                )
            else:
                mine_res = {
                    "total_clustered": 0,
                    "inserted": 0,
                    "skipped_existing": 0,
                    "scanned_videos": 0,
                    "effective_since": "up_to_date",
                }
                mine_summary = "语料库全部场次均已扫描，本次无需重复挖掘（新增候选 0 条）"
        else:
            mine_res = mine_candidates(
                cfg.corpus_db_path,
                ledger_db,
                since_date=None,
                min_priority=min_priority,
            )
            mine_res["effective_since"] = "full_history"
            mine_summary = f"全量重扫 {mine_res.get('scanned_videos', 0)} 场，新增候选 {mine_res.get('inserted', 0)} 条（跳过已有 {mine_res.get('skipped_existing', 0)} 条）"
        inserted_candidates: List[Dict[str, Any]] = []
        if int(mine_res.get("inserted", 0)) > 0:
            with ledger_db.connect() as conn:
                crows = conn.execute(
                    """
                    SELECT id, bvid, page, pub_date, up_name, primary_speaker, video_title,
                           hit_start_sec, hit_text, priority_score, trigger_keywords
                    FROM candidates
                    WHERE id > ?
                    ORDER BY priority_score DESC, id DESC
                    LIMIT 50
                    """,
                    (max_cand_id_before,),
                ).fetchall()
                for cr in crows:
                    try:
                        kws = json.loads(cr["trigger_keywords"] or "[]")
                    except Exception:
                        kws = []
                    inserted_candidates.append(
                        {
                            "id": int(cr["id"]),
                            "bvid": cr["bvid"] or "",
                            "page": int(cr["page"] or 1),
                            "pub_date": cr["pub_date"] or "",
                            "speaker": cr["primary_speaker"] or cr["up_name"] or "",
                            "video_title": cr["video_title"] or "",
                            "start_sec": float(cr["hit_start_sec"] or 0.0),
                            "quote": cr["hit_text"] or "",
                            "priority_score": int(cr["priority_score"] or 0),
                            "keywords": kws,
                        }
                    )
        mine_res["inserted_candidates"] = inserted_candidates
        steps.append(
            {
                "step": "mine",
                "label": "增量挖掘字幕库新场次",
                "ok": True,
                "elapsed_sec": round(time.perf_counter() - s0, 2),
                "summary": mine_summary,
                "details": {
                    "effective_since": mine_res.get("effective_since", ""),
                    "scanned_videos": mine_res.get("scanned_video_list", []),
                    "inserted_candidates": inserted_candidates,
                    "keyword_counts": mine_res.get("keyword_counts", {}),
                },
            }
        )
    else:
        steps.append(
            {
                "step": "mine",
                "label": "增量挖掘字幕库新场次",
                "ok": corpus_ok or (not run_mine),
                "elapsed_sec": 0.0,
                "summary": "跳过（未检测到本地《枝江数据库》或已关闭）",
            }
        )

    # Step 1.5: 自动结构化提取（已配 LLM_API_KEY 时直连 DeepSeek 等国内模型，未配置或异常时自动降级零 AI 本地规则）
    local_extract_res: Dict[str, Any] = {"skipped": True}
    if run_local_extract and not run_export_batches:
        s0 = time.perf_counter()
        if did_mine and incremental and int(mine_res.get("inserted", 0)) == 0:
            local_extract_res = {
                "scanned_pending": 0,
                "extracted_count": 0,
                "created_items": 0,
                "merged_items": 0,
                "skipped_count": 0,
                "skipped_no_new_candidates": True,
            }
            le_label = "自动结构化提取"
            le_summary = "本次无新增候选，跳过提取"
        elif cfg.llm_api_key:
            try:
                # 增量挖掘时仅审本次新增候选，与挖掘门槛（默认 70）保持对齐，避免 70~74 分新候选被静默跳过；
                # 非增量/全量模式仍保持 >=75，避免误抽空历史低分积压池。
                llm_min_prio = min_priority if (did_mine and incremental) else max(75, min_priority)
                local_extract_res = extract_candidates_via_llm(
                    ledger_db,
                    api_key=cfg.llm_api_key,
                    base_url=cfg.llm_base_url,
                    model=cfg.llm_model,
                    min_priority=llm_min_prio,
                    min_candidate_id=(max_cand_id_before + 1) if (did_mine and incremental) else None,
                    batch_size=30,
                    limit=300,
                    auto_publish=False,
                    dry_run=False,
                )
                le_label = f"直连大模型提取 ({cfg.llm_model})"
                le_summary = (
                    f"扫描 {local_extract_res.get('scanned_pending', 0)} 条（{local_extract_res.get('api_calls', 0)} 次调用）："
                    f"有效 {local_extract_res.get('valid_promises', 0)} 条（新建 {local_extract_res.get('created_items', 0)} / "
                    f"合并 {local_extract_res.get('merged_items', 0)}），过滤 {local_extract_res.get('rejected_count', 0)} 条"
                )
            except Exception as exc:
                local_extract_res = extract_candidates_locally(
                    ledger_db,
                    min_priority=max(75, min_priority),
                    min_candidate_id=(max_cand_id_before + 1) if (did_mine and incremental) else None,
                    limit=500,
                    auto_publish=False,
                    dry_run=False,
                )
                le_label = "本地规则提取（大模型降级兜底）"
                le_summary = (
                    f"大模型调用失败({exc})，已降级零 AI 本地提取："
                    f"提取 {local_extract_res.get('extracted_count', 0)} 条，跳过 {local_extract_res.get('skipped_count', 0)} 条"
                )
        else:
            local_extract_res = extract_candidates_locally(
                ledger_db,
                min_priority=max(75, min_priority),
                min_candidate_id=(max_cand_id_before + 1) if (did_mine and incremental) else None,
                limit=500,
                auto_publish=False,
                dry_run=False,
            )
            le_label = "本地规则结构化提取（零 AI）"
            le_summary = (
                f"扫描待提取 {local_extract_res.get('scanned_pending', 0)} 条："
                f"提取 {local_extract_res.get('extracted_count', 0)} 条（新建 {local_extract_res.get('created_items', 0)} / "
                f"合并 {local_extract_res.get('merged_items', 0)}），过滤噪音 {local_extract_res.get('skipped_count', 0)} 条"
            )
        le_details: Dict[str, Any] = {
            "mode": (
                "skipped"
                if local_extract_res.get("skipped_no_new_candidates")
                else ("llm" if local_extract_res.get("provider_model") else "local")
            ),
            "model": local_extract_res.get("provider_model", ""),
            "records": local_extract_res.get("records", []),
            "samples": local_extract_res.get("samples", []),
            "skipped_samples": local_extract_res.get("skipped_samples", []),
            "errors": local_extract_res.get("errors", []),
        }
        steps.append(
            {
                "step": "local_extract",
                "label": le_label,
                "ok": True,
                "elapsed_sec": round(time.perf_counter() - s0, 2),
                "summary": le_summary,
                "details": le_details,
            }
        )

    # Step 2: 换源重定向修复 + 缺失上下文补全
    s0 = time.perf_counter()
    redirect_res = (
        resolve_bvid_redirects(cfg.corpus_db_path, ledger_db, dry_run=False)
        if corpus_ok
        else {"checked": 0, "redirected": 0, "missing_in_corpus": 0}
    )
    backfill_res = backfill_missing_contexts(ledger_db, cfg.corpus_db_path if corpus_ok else None, dry_run=False)
    steps.append(
        {
            "step": "repair_context",
            "label": "BV 换源校验与上下文补齐",
            "ok": True,
            "elapsed_sec": round(time.perf_counter() - s0, 2),
            "summary": f"修正换源 {redirect_res.get('redirected', 0)} 条，补全上下文 {backfill_res.get('backfilled_mentions', 0)} 条，清理忽略标记 {backfill_res.get('repaired_rejected_flags', 0)} 条",
            "details": {
                "redirects": redirect_res,
                "backfill": backfill_res,
            },
        }
    )

    # Step 3: 自动代码审校 + 语料库还债线索扫描
    review_res: Dict[str, Any] = {}
    match_res: Dict[str, Any] = {}
    s0 = time.perf_counter()
    if run_auto_review:
        review_res = auto_review_items(
            ledger_db,
            cfg.corpus_db_path if corpus_ok else None,
            approve_min_conf=approve_min_conf,
            auto_match_fulfillments=run_match and corpus_ok,
            dry_run=False,
        )
        steps.append(
            {
                "step": "auto_review",
                "label": "自动代码审校与还债线索扫描",
                "ok": True,
                "elapsed_sec": round(time.perf_counter() - s0, 2),
                "summary": (
                    f"自动公开 {review_res.get('auto_approved_count', 0)} 条，"
                    f"自动合并 {review_res.get('auto_merged_count', 0)} 条，"
                    f"留审 {review_res.get('kept_for_human_count', 0)} 条，"
                    f"新增还债线索 {review_res.get('fulfillments', {}).get('corpus_clues_added', 0)} 条"
                ),
                "details": {
                    "approved_sample": review_res.get("approved_sample", []),
                    "merged_pairs": review_res.get("merged_pairs", []),
                    "kept_sample": review_res.get("kept_sample", []),
                    "rejected_sample": review_res.get("rejected_sample", []),
                    "fulfillments": review_res.get("fulfillments", {}),
                },
            }
        )
    elif run_match and corpus_ok:
        match_res = match_fulfillments_from_corpus(cfg.corpus_db_path, ledger_db)
        steps.append(
            {
                "step": "match",
                "label": "扫描语料库还债线索",
                "ok": True,
                "elapsed_sec": round(time.perf_counter() - s0, 2),
                "summary": f"扫描 {match_res.get('checked_items', 0)} 条，新增还债线索 {match_res.get('corpus_clues_added', 0)} 条",
                "details": {
                    "checked_items": match_res.get("checked_items", 0),
                    "added_clues": match_res.get("added_clues", []),
                },
            }
        )

    # Step 4: 导出新批次供 Gemini 网页版提取（若本轮执行了挖掘，仅打包本轮新挖出的高分候选，绝不反复抽空历史积压池）
    export_batch_res: Dict[str, Any] = {
        "exported_batches": [],
        "exported_candidates": 0,
        "remaining_available": 0,
    }
    if run_export_batches:
        s0 = time.perf_counter()
        export_min_prio = max(75, min_priority)
        _, backlog_pending_total = ledger_db.list_candidates(
            status="pending",
            min_priority=export_min_prio,
            limit=1,
            offset=0,
        )
        if did_mine and int(mine_res.get("inserted", 0)) == 0:
            export_batch_res = {
                "exported_batches": [],
                "exported_candidates": 0,
                "remaining_available": backlog_pending_total,
                "skipped_no_new_candidates": True,
            }
            summary_text = (
                f"本次无新增候选，未生成新批次（历史待提取池尚有 {backlog_pending_total} 条，可在右侧按需点「再导出 5 个新批次」）"
                if backlog_pending_total > 0
                else "本次无新增候选，暂无待导出批次"
            )
        else:
            export_batch_res = export_gemini_batches(
                ledger_db,
                cfg.exports_dir,
                batch_size=export_batch_size,
                max_batches=export_max_batches,
                min_priority=export_min_prio,
                only_pending=True,
                after_id=max_cand_id_before if did_mine else None,
            )
            if export_batch_res.get("exported_batches"):
                summary_text = (
                    f"新导出 {len(export_batch_res['exported_batches'])} 批"
                    f"（共 {export_batch_res.get('exported_candidates', 0)} 条本次新增高分候选）"
                )
            elif did_mine:
                summary_text = (
                    f"本次新增 {mine_res.get('inserted', 0)} 条候选，但均未达导出分数线（≥{export_min_prio}），未生成新批次"
                )
            else:
                summary_text = "暂无新的高分待导出候选"
        steps.append(
            {
                "step": "export_batches",
                "label": "打包新候选为 Gemini 提示词批次",
                "ok": True,
                "elapsed_sec": round(time.perf_counter() - s0, 2),
                "summary": summary_text,
            }
        )

    # Step 5: 刷新公开静态 JSON 快照
    static_res: Dict[str, Any] = {}
    if run_export_static:
        s0 = time.perf_counter()
        out_path = cfg.project_root / "frontend" / "data" / "ledger_snapshot.json"
        snap = ledger_db.export_public_snapshot(out_path, cfg.meta)
        static_res = {
            "path": str(out_path),
            "total": snap["total"],
            "generated_at": snap["generated_at"],
        }
        steps.append(
            {
                "step": "export_static",
                "label": "刷新前端公开静态快照",
                "ok": True,
                "elapsed_sec": round(time.perf_counter() - s0, 2),
                "summary": f"已写入 {snap['total']} 条公开账目 -> ledger_snapshot.json",
                "details": static_res,
            }
        )

    # Step 6: 全库健康体检
    s0 = time.perf_counter()
    health = audit_ledger_health(ledger_db, cfg.corpus_db_path if corpus_ok else None)
    steps.append(
        {
            "step": "health_audit",
            "label": "账本完整性健康巡检",
            "ok": health["healthy"],
            "elapsed_sec": round(time.perf_counter() - s0, 2),
            "summary": (
                f"全部 {health['total_public']} 条公开账目体检通过（0 异常）"
                if health["healthy"]
                else f"发现 {health['issues_count']} 处待修项，请在下方健康报告查看"
            ),
            "details": {
                "summary": health.get("summary", {}),
                "details": health.get("details", {}),
                "checked_at": health.get("checked_at", ""),
            },
        }
    )

    return {
        "ok": True,
        "ran_at": now_iso(),
        "total_elapsed_sec": round(time.perf_counter() - t0, 2),
        "steps": steps,
        "mine": mine_res,
        "local_extract": local_extract_res,
        "redirects": redirect_res,
        "backfill": backfill_res,
        "auto_review": review_res,
        "match": match_res,
        "export_batches": export_batch_res,
        "static_snapshot": static_res,
        "health": health,
    }
