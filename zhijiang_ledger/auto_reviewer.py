"""纯代码自动审校引擎（告别纯人工逐条点审，以后增量更新全自动跑）.

职责：
1. 自动校验并修正原片 BV 换源重定向（只读查询《枝江数据库》videos.extra_meta）；
2. 自动去重并合并「同成员 + 高相似标题」的重复待审账单；
3. 按可配置的确定性规则自动分级：
   - 明显低质/误报噪声 -> 自动标为 rejected；
   - 高置信度 + 标题具体 + 有效 BV 与日期 -> 自动通过公开为 owed；
   - 仅保留真正需要人眼的少数条目（如「待补名称」、置信度不足、成员待确认、超短泛词）在 pending_review，
     并把留审原因写入 note，审校页一眼看清为什么需要人工看一眼；
4. 联动只读《枝江数据库》自动扫描疑似还债成果：
   - 对“后续回放标题/简介精准命中歌名”或“正式投稿精准命中”的高置信成果（score >= 0.90），
     可选自动确认为正式还债成果并推进状态为 fulfilled！
"""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .db import LedgerDB, normalize_title, now_iso
from .matcher import match_fulfillments_from_corpus
from .miner import open_corpus_readonly

_NEEDS_NAME_MARKERS = ("待补", "未知", "未命名", "待确认", "某首", "某个")
_TOO_VAGUE_TITLES = {
    "唱歌", "跳舞", "直播", "歌回", "舞回", "杂谈", "聊天", "游戏",
    "翻唱", "翻跳", "弹唱", "弹唱回", "整活", "记账", "画饼", "惩罚",
    "欠歌", "欠舞", "惩罚局", "小本本记账", "小本本记录", "投稿录音",
}
_VIDEO_TITLE_RE = re.compile(r"【|】|直播回放|直播录像|首播|小剧场|bilibili|DAY\d+", re.I)
_META_JUNK_RE = re.compile(r"欠债|欠账|还债|歌债|练习进展|惩罚局|小本本|投稿录音|录制的歌|^欠歌$|待补名称（简述）")
_JOKE_CUES = ("开玩笑", "才怪", "骗你的", "不准记账", "别记账", "不要记账")
_BRACKET_RE = re.compile(r"[（(【\[][^）)】\]]*[）)】\]]")
_BVID_VALID_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")


def _core_title(title: str) -> str:
    """去掉括号补充说明后再规范化，用于检测如 'Lonely Christmas' 与 'Lonely Christmas（粤语版）' 的高度相似."""
    stripped = _BRACKET_RE.sub("", title or "")
    return normalize_title(stripped) or normalize_title(title or "")


def _title_similarity(a: str, b: str) -> float:
    na, nb = _core_title(a), _core_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def resolve_bvid_redirects(
    corpus_db_path: Path,
    ledger_db: LedgerDB,
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """只读检查《枝江数据库》是否存在换源重定向，若存在则自动把 ledger_mentions 的失效旧 BV 替换为有效新 BV."""
    if not corpus_db_path.exists():
        return {"checked": 0, "redirected": 0, "missing_in_corpus": 0}

    cconn = open_corpus_readonly(corpus_db_path)
    checked = 0
    redirected = 0
    missing = 0
    changes: List[Dict[str, Any]] = []
    try:
        with ledger_db.connect() as lconn:
            rows = lconn.execute(
                "SELECT id, bvid, page FROM ledger_mentions WHERE bvid != ''"
            ).fetchall()
            for r in rows:
                checked += 1
                bv = (r["bvid"] or "").strip()
                pg = int(r["page"] or 1)
                vrow = cconn.execute(
                    "SELECT bvid, page, is_visible, extra_meta FROM videos WHERE bvid = ? AND page = ? LIMIT 1",
                    (bv, pg),
                ).fetchone()
                if not vrow:
                    # 尝试不限 page 查一次，避免 page 号偏差
                    vrow = cconn.execute(
                        "SELECT bvid, page, is_visible, extra_meta FROM videos WHERE bvid = ? ORDER BY is_visible DESC, page ASC LIMIT 1",
                        (bv,),
                    ).fetchone()
                if not vrow:
                    missing += 1
                    continue

                if int(vrow["is_visible"] or 0) == 0:
                    try:
                        meta = json.loads(vrow["extra_meta"] or "{}")
                    except Exception:
                        meta = {}
                    rep = meta.get("replaced_by") or meta.get("redirect_to") or {}
                    new_bv = ""
                    new_pg = pg
                    if isinstance(rep, dict):
                        new_bv = str(rep.get("bvid") or rep.get("target_bvid") or "").strip()
                        if rep.get("page") or rep.get("target_page"):
                            new_pg = int(rep.get("page") or rep.get("target_page"))
                    elif isinstance(rep, str):
                        new_bv = rep.strip()
                    if new_bv and _BVID_VALID_RE.match(new_bv):
                        redirected += 1
                        if len(changes) < 30:
                            changes.append(
                                {
                                    "mention_id": int(r["id"]),
                                    "old_bvid": bv,
                                    "old_page": pg,
                                    "new_bvid": new_bv,
                                    "new_page": new_pg,
                                }
                            )
                        if not dry_run:
                            lconn.execute(
                                "UPDATE ledger_mentions SET bvid = ?, page = ? WHERE id = ?",
                                (new_bv, new_pg, int(r["id"])),
                            )
    finally:
        cconn.close()

    return {"checked": checked, "redirected": redirected, "missing_in_corpus": missing, "changes": changes}


def auto_review_items(
    ledger_db: LedgerDB,
    corpus_db_path: Optional[Path] = None,
    *,
    approve_min_conf: float = 0.85,
    reject_max_conf: float = 0.55,
    merge_similarity: float = 0.88,
    auto_match_fulfillments: bool = True,
    auto_verify_fulfill_score: float = 0.90,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """对所有 pending_review 账单执行纯代码自动审校（去重合并 + 分级通过/忽略/留审 + 自动匹配还债）."""
    redirect_report = (
        resolve_bvid_redirects(corpus_db_path, ledger_db, dry_run=dry_run)
        if corpus_db_path and corpus_db_path.exists()
        else {"checked": 0, "redirected": 0, "missing_in_corpus": 0}
    )

    # 1. 加载待审项与已存在活跃项
    pending_items, _ = ledger_db.query_items(
        public_only=False, statuses=["pending_review"], sort="oldest", limit=5000
    )
    active_items, _ = ledger_db.query_items(
        public_only=False,
        statuses=["owed", "in_progress", "fulfilled", "partial", "cancelled"],
        limit=5000,
    )

    merged_pairs: List[Dict[str, Any]] = []
    auto_approved: List[Dict[str, Any]] = []
    auto_rejected: List[Dict[str, Any]] = []
    kept_for_human: List[Dict[str, Any]] = []

    # 追踪已经作为基准的项（同批 pending 之间也能互相去重）
    canonical_pool: List[Dict[str, Any]] = list(active_items)

    for it in pending_items:
        item_id = int(it["id"])
        title = (it.get("work_title") or "").strip()
        norm = normalize_title(title)
        members_key = it.get("members_key") or ""
        conf = float(it.get("confidence") or 0.0)
        strength = it.get("promise_strength") or "casual"
        mentions = it.get("mentions") or []
        has_valid_bv = any(_BVID_VALID_RE.match((m.get("bvid") or "").strip()) for m in mentions)

        # Step A: 尝试与已有/同批高相似条目自动合并（跳过“待补名称”）
        is_needs_name = any(mk in title for mk in _NEEDS_NAME_MARKERS)
        if not is_needs_name and len(norm) >= 2:
            matched_target: Optional[Dict[str, Any]] = None
            for base in canonical_pool:
                if base["id"] == item_id:
                    continue
                if base.get("members_key") != members_key:
                    continue
                sim = _title_similarity(title, base.get("work_title", ""))
                if sim >= merge_similarity:
                    matched_target = base
                    break
            if matched_target is not None:
                merged_pairs.append(
                    {
                        "source_id": item_id,
                        "source_title": title,
                        "target_id": matched_target["id"],
                        "target_title": matched_target["work_title"],
                    }
                )
                if not dry_run:
                    ledger_db.merge_items(int(matched_target["id"]), item_id)
                continue

        # Step B: 规则判别 — 低质/视频标题/空泛元信息/明显玩笑直接自动忽略
        quotes_blob = " ".join((m.get("quote") or "") for m in mentions) + " " + (it.get("summary") or "")
        if not norm or conf < reject_max_conf:
            reason = f"代码自动忽略：置信度过低 ({conf:.2f}) 或标题为空"
            auto_rejected.append({"id": item_id, "title": title, "reason": reason})
            if not dry_run:
                ledger_db.update_item(item_id, {"status": "rejected", "note": _append_audit_note(it.get("note", ""), reason)})
            continue
        if _VIDEO_TITLE_RE.search(title) or _META_JUNK_RE.search(title):
            reason = "代码自动忽略：疑似原视频标题或空泛元信息"
            auto_rejected.append({"id": item_id, "title": title, "reason": reason})
            if not dry_run:
                ledger_db.update_item(item_id, {"status": "rejected", "note": _append_audit_note(it.get("note", ""), reason)})
            continue
        if any(jk in quotes_blob for jk in _JOKE_CUES) or (strength == "tease" and conf < 0.92):
            reason = "代码自动忽略：起哄/玩笑/拒绝记账"
            auto_rejected.append({"id": item_id, "title": title, "reason": reason})
            if not dry_run:
                ledger_db.update_item(item_id, {"status": "rejected", "note": _append_audit_note(it.get("note", ""), reason)})
            continue

        # Step C: 检查是否命中「必须留给人工复核」的护栏条件
        hold_reasons: List[str] = []
        if is_needs_name:
            hold_reasons.append("需核对原视频补全具体名称")
        if members_key in ("", "待确认"):
            hold_reasons.append("债务人待确认")
        if title in _TOO_VAGUE_TITLES or (len(norm) < 2 and it.get("category") not in ("song", "dance")):
            hold_reasons.append("标题较宽泛，建议细化事项名称")
        if conf < approve_min_conf:
            hold_reasons.append(f"置信度 {conf:.2f} < {approve_min_conf:.2f}")
        if not has_valid_bv and not it.get("first_promised_date"):
            hold_reasons.append("缺少有效 BV 号与立账日期")
        if strength == "tease" and conf < 0.88:
            hold_reasons.append("属起哄/画饼类且置信度未达 0.88")

        if hold_reasons:
            reason_str = "留审原因：" + "；".join(hold_reasons)
            kept_for_human.append({"id": item_id, "title": title, "reasons": hold_reasons})
            if not dry_run:
                ledger_db.update_item(item_id, {"note": _append_audit_note(it.get("note", ""), reason_str)})
            canonical_pool.append(it)
            continue

        # Step D: 全部通过 -> 自动公开为 owed！
        auto_approved.append(
            {
                "id": item_id,
                "members": it.get("members", []),
                "category": it.get("category"),
                "title": title,
                "confidence": conf,
            }
        )
        if not dry_run:
            ledger_db.update_item(item_id, {"status": "owed"})
        canonical_pool.append({**it, "status": "owed"})

    # 2. 联动自动还债检索 + 高置信成果自动核验
    fulfill_report: Dict[str, Any] = {
        "corpus_clues_added": 0,
        "official_work_clues_added": 0,
        "auto_verified_fulfilled": 0,
        "added_clues": [],
        "auto_verified_list": [],
    }
    if auto_match_fulfillments and corpus_db_path and corpus_db_path.exists() and not dry_run:
        mres = match_fulfillments_from_corpus(corpus_db_path, ledger_db)
        fulfill_report["corpus_clues_added"] = mres["corpus_clues_added"]
        fulfill_report["official_work_clues_added"] = mres["official_work_clues_added"]
        fulfill_report["added_clues"] = mres.get("added_clues", [])

        # 将极高置信度的成果（如正式投稿命中 score>=0.90）自动确认为已还债
        auto_ver = 0
        auto_ver_list: List[Dict[str, Any]] = []
        with ledger_db.connect() as conn:
            high_clues = conn.execute(
                """
                SELECT id, item_id, title, match_score
                FROM ledger_fulfillments
                WHERE verified = 0 AND match_score >= ?
                """,
                (float(auto_verify_fulfill_score),),
            ).fetchall()
        for hc in high_clues:
            ledger_db.verify_fulfillment(int(hc["id"]), verified=True, auto_mark_fulfilled=True)
            auto_ver += 1
            if len(auto_ver_list) < 30:
                auto_ver_list.append(
                    {
                        "fulfillment_id": int(hc["id"]),
                        "item_id": int(hc["item_id"]),
                        "title": hc["title"] or "",
                        "match_score": float(hc["match_score"] or 0.0),
                    }
                )
        fulfill_report["auto_verified_fulfilled"] = auto_ver
        fulfill_report["auto_verified_list"] = auto_ver_list

    return {
        "dry_run": dry_run,
        "scanned_pending": len(pending_items),
        "auto_approved_count": len(auto_approved),
        "auto_merged_count": len(merged_pairs),
        "auto_rejected_count": len(auto_rejected),
        "kept_for_human_count": len(kept_for_human),
        "redirects": redirect_report,
        "fulfillments": fulfill_report,
        "approved_sample": auto_approved[:15],
        "merged_pairs": merged_pairs[:20],
        "kept_sample": kept_for_human[:20],
        "rejected_sample": auto_rejected[:20],
        "ran_at": now_iso(),
    }


def _append_audit_note(existing: str, audit_line: str) -> str:
    clean_lines = [
        ln for ln in (existing or "").splitlines()
        if ln.strip() and not ln.strip().startswith("留审原因：") and not ln.strip().startswith("代码自动忽略：")
    ]
    clean_lines.append(audit_line)
    return "\n".join(clean_lines)
