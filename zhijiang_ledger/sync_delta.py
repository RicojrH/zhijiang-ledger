"""增量热同步引擎：比对本地与云端账本清单，仅打包传输新增、变动或删除的账目（通常仅几 KB），
在云端 SQLite WAL 模式下原子热写入并原地刷新静态快照，零停服、零全量覆盖。"""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .db import LedgerDB

ITEM_COLS: Tuple[str, ...] = (
    "id",
    "members_json",
    "members_key",
    "category",
    "work_title",
    "norm_title",
    "work_aliases",
    "status",
    "promise_strength",
    "first_promised_date",
    "last_mentioned_date",
    "fulfilled_date",
    "summary",
    "note",
    "tags_json",
    "source_type",
    "confidence",
    "is_public",
    "created_at",
    "updated_at",
)

# 故意不将 candidate_id 纳入云端内容签名：云端只读库不存储本地挖掘候选表 candidates，
# apply_delta 写入时会按目标库 candidates 存在性安全置 NULL，避免外键冲突与重复同步。
MENTION_COLS: Tuple[str, ...] = (
    "id",
    "item_id",
    "mention_type",
    "bvid",
    "page",
    "start_sec",
    "end_sec",
    "pub_date",
    "up_name",
    "speaker_name",
    "video_title",
    "quote",
    "context_snapshot",
    "created_at",
)

FULFILLMENT_COLS: Tuple[str, ...] = (
    "id",
    "item_id",
    "fulfill_type",
    "bvid",
    "page",
    "start_sec",
    "url",
    "title",
    "pub_date",
    "note",
    "match_source",
    "match_score",
    "verified",
    "created_at",
)


def _norm_float(val: Any) -> float:
    try:
        return round(float(val or 0.0), 4)
    except (TypeError, ValueError):
        return 0.0


def _norm_int(val: Any) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _norm_str(val: Any) -> str:
    return "" if val is None else str(val)


def _canonical_item_tuple(row: Any) -> List[Any]:
    return [
        _norm_int(row["id"]),
        _norm_str(row["members_json"]),
        _norm_str(row["members_key"]),
        _norm_str(row["category"]),
        _norm_str(row["work_title"]),
        _norm_str(row["norm_title"]),
        _norm_str(row["work_aliases"]),
        _norm_str(row["status"]),
        _norm_str(row["promise_strength"]),
        _norm_str(row["first_promised_date"]),
        _norm_str(row["last_mentioned_date"]),
        _norm_str(row["fulfilled_date"]),
        _norm_str(row["summary"]),
        _norm_str(row["note"]),
        _norm_str(row["tags_json"]),
        _norm_str(row["source_type"]),
        _norm_float(row["confidence"]),
        _norm_int(row["is_public"]),
        _norm_str(row["created_at"]),
        _norm_str(row["updated_at"]),
    ]


def _canonical_mention_tuple(row: Any) -> List[Any]:
    return [
        _norm_int(row["id"]),
        _norm_int(row["item_id"]),
        _norm_str(row["mention_type"]),
        _norm_str(row["bvid"]),
        _norm_int(row["page"]) or 1,
        _norm_float(row["start_sec"]),
        _norm_float(row["end_sec"]),
        _norm_str(row["pub_date"]),
        _norm_str(row["up_name"]),
        _norm_str(row["speaker_name"]),
        _norm_str(row["video_title"]),
        _norm_str(row["quote"]),
        _norm_str(row["context_snapshot"]),
        _norm_str(row["created_at"]),
    ]


def _canonical_fulfillment_tuple(row: Any) -> List[Any]:
    return [
        _norm_int(row["id"]),
        _norm_int(row["item_id"]),
        _norm_str(row["fulfill_type"]),
        _norm_str(row["bvid"]),
        _norm_int(row["page"]) or 1,
        _norm_float(row["start_sec"]),
        _norm_str(row["url"]),
        _norm_str(row["title"]),
        _norm_str(row["pub_date"]),
        _norm_str(row["note"]),
        _norm_str(row["match_source"]),
        _norm_float(row["match_score"]),
        _norm_int(row["verified"]),
        _norm_str(row["created_at"]),
    ]


def _compute_item_hash(
    item_row: Any,
    mention_rows: Sequence[Any],
    fulfillment_rows: Sequence[Any],
) -> str:
    payload = [
        _canonical_item_tuple(item_row),
        [_canonical_mention_tuple(m) for m in mention_rows],
        [_canonical_fulfillment_tuple(f) for f in fulfillment_rows],
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def build_manifest(db: LedgerDB) -> Dict[str, Dict[str, Any]]:
    """导出当前账本所有条目的轻量内容签名清单（覆盖主表 + 证据时间线 + 还债成果）."""
    db.init_db()
    manifest: Dict[str, Dict[str, Any]] = {}
    with db.connect() as conn:
        item_rows = conn.execute(
            f"SELECT {', '.join(ITEM_COLS)} FROM ledger_items ORDER BY id ASC"
        ).fetchall()
        mention_rows = conn.execute(
            f"SELECT {', '.join(MENTION_COLS)} FROM ledger_mentions ORDER BY item_id ASC, id ASC"
        ).fetchall()
        fulfill_rows = conn.execute(
            f"SELECT {', '.join(FULFILLMENT_COLS)} FROM ledger_fulfillments ORDER BY item_id ASC, id ASC"
        ).fetchall()

    mentions_by_item: Dict[int, List[Any]] = {}
    for m in mention_rows:
        mentions_by_item.setdefault(int(m["item_id"]), []).append(m)

    fulfill_by_item: Dict[int, List[Any]] = {}
    for f in fulfill_rows:
        fulfill_by_item.setdefault(int(f["item_id"]), []).append(f)

    for r in item_rows:
        iid = int(r["id"])
        sig = _compute_item_hash(
            r,
            mentions_by_item.get(iid, ()),
            fulfill_by_item.get(iid, ()),
        )
        manifest[str(iid)] = {
            "hash": sig,
            "updated_at": _norm_str(r["updated_at"]),
            "status": _norm_str(r["status"]),
            "is_public": _norm_int(r["is_public"]),
        }
    return manifest


def _is_item_changed(local_entry: Dict[str, Any], remote_entry: Optional[Dict[str, Any]]) -> bool:
    if remote_entry is None:
        return True
    if str(local_entry.get("hash") or "") != str(remote_entry.get("hash") or ""):
        return True
    return False


def export_delta(
    db: LedgerDB,
    remote_manifest: Dict[str, Dict[str, Any]],
    out_path: str | Path,
    *,
    include_deletes: bool = True,
    max_items: int = 0,
) -> Dict[str, Any]:
    """对比本地账本与云端清单，仅导出新增/变动条目及其证据与还债成果到 gzip JSON 补丁包.

    max_items > 0 时分批导出，防止首次建库或大批量清洗时单包过大导致低配云主机内存抖动。
    """
    local_manifest = build_manifest(db)
    changed_ids: List[int] = []
    new_items = 0
    updated_items = 0

    for key, loc in local_manifest.items():
        rem = remote_manifest.get(key)
        if _is_item_changed(loc, rem):
            changed_ids.append(int(key))
            if rem is None:
                new_items += 1
            else:
                updated_items += 1

    # 检测本地已删除但云端仍存在的条目（带防误清库安全阈值）
    deleted_ids: List[int] = []
    deletes_skipped_safety = 0
    if include_deletes and remote_manifest and local_manifest:
        raw_deleted: List[int] = []
        for key in remote_manifest:
            if key not in local_manifest and str(key).isdigit():
                raw_deleted.append(int(key))
        max_safe_deletes = max(50, int(len(remote_manifest) * 0.2))
        if len(remote_manifest) <= 20 or len(raw_deleted) <= max_safe_deletes:
            deleted_ids = sorted(raw_deleted)
        else:
            deletes_skipped_safety = len(raw_deleted)

    changed_ids.sort()
    total_changed = len(changed_ids)
    batch_limit = int(max_items) if max_items and int(max_items) > 0 else 0
    batch_ids = changed_ids[:batch_limit] if batch_limit > 0 else changed_ids
    items_remaining = max(0, total_changed - len(batch_ids))
    # 分批模式下仅在最后一批附带删除清单，避免在多批循环中重复下发或提前触发删除
    batch_deleted_ids = deleted_ids if items_remaining == 0 else []

    items_payload: List[Dict[str, Any]] = []
    mentions_exported = 0
    fulfillments_exported = 0

    if batch_ids:
        ph = ",".join("?" for _ in batch_ids)
        with db.connect() as conn:
            item_rows = conn.execute(
                f"SELECT {', '.join(ITEM_COLS)} FROM ledger_items WHERE id IN ({ph}) ORDER BY id ASC",
                batch_ids,
            ).fetchall()
            mention_rows = conn.execute(
                f"SELECT {', '.join(MENTION_COLS)}, candidate_id FROM ledger_mentions WHERE item_id IN ({ph}) ORDER BY item_id ASC, id ASC",
                batch_ids,
            ).fetchall()
            fulfill_rows = conn.execute(
                f"SELECT {', '.join(FULFILLMENT_COLS)} FROM ledger_fulfillments WHERE item_id IN ({ph}) ORDER BY item_id ASC, id ASC",
                batch_ids,
            ).fetchall()

        mentions_by_item: Dict[int, List[Dict[str, Any]]] = {}
        for m in mention_rows:
            md = {col: m[col] for col in MENTION_COLS}
            md["candidate_id"] = m["candidate_id"]
            mentions_by_item.setdefault(int(m["item_id"]), []).append(md)

        fulfill_by_item: Dict[int, List[Dict[str, Any]]] = {}
        for f in fulfill_rows:
            fd = {col: f[col] for col in FULFILLMENT_COLS}
            fulfill_by_item.setdefault(int(f["item_id"]), []).append(fd)

        for r in item_rows:
            iid = int(r["id"])
            m_list = mentions_by_item.get(iid, [])
            f_list = fulfill_by_item.get(iid, [])
            mentions_exported += len(m_list)
            fulfillments_exported += len(f_list)
            items_payload.append(
                {
                    "item": {col: r[col] for col in ITEM_COLS},
                    "mentions": m_list,
                    "fulfillments": f_list,
                }
            )

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "items_count": len(items_payload),
        "deleted_count": len(batch_deleted_ids),
        "mentions_count": mentions_exported,
        "fulfillments_count": fulfillments_exported,
        "items": items_payload,
        "deleted_item_ids": batch_deleted_ids,
    }
    raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with gzip.open(out, "wb", compresslevel=6) as gz:
        gz.write(raw_bytes)

    size_kb = round(out.stat().st_size / 1024.0, 2)
    return {
        "status": "ok",
        "out_path": str(out),
        "local_items": len(local_manifest),
        "remote_items": len(remote_manifest),
        "items_changed": len(items_payload),
        "items_total_changed": total_changed,
        "items_remaining": items_remaining,
        "items_new": new_items,
        "items_updated": updated_items,
        "items_deleted": len(batch_deleted_ids),
        "items_total_deleted": len(deleted_ids),
        "deletes_skipped_safety": deletes_skipped_safety,
        "mentions_exported": mentions_exported,
        "fulfillments_exported": fulfillments_exported,
        "delta_size_kb": size_kb,
    }


def apply_delta(
    db: LedgerDB,
    delta_path: str | Path,
    *,
    refresh_static: bool = True,
    meta: Optional[Dict[str, Any]] = None,
    snapshot_path: Optional[Path] = None,
    project_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """在云端账本库上热应用增量补丁包（SQLite WAL 单事务写入 + 非阻塞 PASSIVE checkpoint，零停服）."""
    db.init_db()
    path = Path(delta_path)
    if not path.exists():
        raise FileNotFoundError(f"增量补丁文件不存在: {path}")

    raw = path.read_bytes()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    payload = json.loads(raw.decode("utf-8"))

    items = payload.get("items") or []
    deleted_item_ids = payload.get("deleted_item_ids") or []

    items_applied = 0
    items_deleted = 0
    mentions_written = 0
    fulfillments_written = 0

    if items or deleted_item_ids:
        item_placeholders = ", ".join("?" for _ in ITEM_COLS)
        item_cols_sql = ", ".join(ITEM_COLS)
        item_update_sql = ", ".join(f"{c} = excluded.{c}" for c in ITEM_COLS if c != "id")
        upsert_item_sql = f"""
            INSERT INTO ledger_items ({item_cols_sql})
            VALUES ({item_placeholders})
            ON CONFLICT(id) DO UPDATE SET
                {item_update_sql}
        """

        mention_insert_cols = (*MENTION_COLS, "candidate_id")
        mention_placeholders = ", ".join("?" for _ in mention_insert_cols)
        mention_cols_sql = ", ".join(mention_insert_cols)
        insert_mention_sql = f"""
            INSERT OR REPLACE INTO ledger_mentions ({mention_cols_sql})
            VALUES ({mention_placeholders})
        """

        fulfill_placeholders = ", ".join("?" for _ in FULFILLMENT_COLS)
        fulfill_cols_sql = ", ".join(FULFILLMENT_COLS)
        insert_fulfill_sql = f"""
            INSERT OR REPLACE INTO ledger_fulfillments ({fulfill_cols_sql})
            VALUES ({fulfill_placeholders})
        """

        with db.connect() as conn:
            # 1. 先执行删除（ON DELETE CASCADE 会自动清理对应 mentions/fulfillments，避免合并后的子表 ID 冲突）
            for raw_did in deleted_item_ids:
                try:
                    did = int(raw_did)
                except (TypeError, ValueError):
                    continue
                cur = conn.execute("DELETE FROM ledger_items WHERE id = ?", (did,))
                items_deleted += max(0, int(cur.rowcount or 0))

            # 2. 收集所需检查的 candidate_id（仅在目标库存在该候选时保留，否则安全置 NULL）
            needed_cand_ids = {
                int(m["candidate_id"])
                for entry in items
                for m in (entry.get("mentions") or [])
                if m.get("candidate_id") is not None
            }
            existing_cand_ids: set[int] = set()
            if needed_cand_ids:
                cand_list = sorted(needed_cand_ids)
                for offset in range(0, len(cand_list), 500):
                    chunk = cand_list[offset : offset + 500]
                    ph = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT id FROM candidates WHERE id IN ({ph})", chunk
                    ).fetchall()
                    existing_cand_ids.update(int(r["id"]) for r in rows)

            # 3. 逐条热写入账目及其证据与还债成果（保持与本地完全一致的主键 ID）
            for entry in items:
                it = entry.get("item") or {}
                if "id" not in it:
                    continue
                iid = int(it["id"])
                conn.execute(upsert_item_sql, [it.get(c) for c in ITEM_COLS])

                conn.execute("DELETE FROM ledger_mentions WHERE item_id = ?", (iid,))
                m_list = entry.get("mentions") or []
                for m in m_list:
                    raw_cid = m.get("candidate_id")
                    safe_cid = int(raw_cid) if (raw_cid is not None and int(raw_cid) in existing_cand_ids) else None
                    vals = [m.get(c) for c in MENTION_COLS]
                    vals.append(safe_cid)
                    conn.execute(insert_mention_sql, vals)
                    mentions_written += 1

                conn.execute("DELETE FROM ledger_fulfillments WHERE item_id = ?", (iid,))
                f_list = entry.get("fulfillments") or []
                for f in f_list:
                    conn.execute(insert_fulfill_sql, [f.get(c) for c in FULFILLMENT_COLS])
                    fulfillments_written += 1

                items_applied += 1

        # 非阻塞 PASSIVE checkpoint：立即对所有公网只读 worker 生效且零停服、不阻塞并发查询
        conn = db.connect()
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        finally:
            conn.close()

    snapshot_refreshed = False
    if refresh_static and snapshot_path is not None and (items_applied > 0 or items_deleted > 0 or not snapshot_path.exists()):
        db.export_public_snapshot(snapshot_path, meta or {}, project_root=project_root)
        snapshot_refreshed = True

    st = db.get_stats(include_admin=False)
    return {
        "status": "ok",
        "items_applied": items_applied,
        "items_deleted": items_deleted,
        "mentions_written": mentions_written,
        "fulfillments_written": fulfillments_written,
        "snapshot_refreshed": snapshot_refreshed,
        "live_stats": {
            "total_items": st["total_items"],
            "overall_fulfillment_rate": st["overall_fulfillment_rate"],
            "status_counts": st["status_counts"],
            "generated_at": st["generated_at"],
        },
    }
