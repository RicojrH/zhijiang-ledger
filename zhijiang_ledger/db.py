"""独立记账本 SQLite 数据访问层（WAL + 外键约束 + 智能去重归并）."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .config import (
    CATEGORY_ALIAS_MAP,
    PUBLIC_STATUSES,
    VALID_CATEGORIES,
    VALID_FULFILL_TYPES,
    VALID_MENTION_TYPES,
    VALID_PROMISE_STRENGTHS,
    VALID_STATUSES,
)

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

_NORM_RE = re.compile(r"[\s《》「」『』【】\[\]()（）\"'“”‘’·•\-—_~～!！?？,，.。:：;；/\\]+")

DEFAULT_ALIAS_MAP: Dict[str, str] = {
    "嘉然": "嘉然", "然然": "嘉然", "然比": "嘉然", "小嘉然": "嘉然", "diana": "嘉然", "嘉然今天吃什么": "嘉然",
    "贝拉": "贝拉", "拉姐": "贝拉", "小贝拉": "贝拉", "bella": "贝拉", "贝拉kira": "贝拉",
    "乃琳": "乃琳", "乃宝": "乃琳", "琳琳": "乃琳", "奶琳": "乃琳", "eileen": "乃琳", "乃琳queen": "乃琳",
    "向晚": "向晚", "晚晚": "向晚", "晚比": "向晚", "小向晚": "向晚", "ava": "向晚", "向晚大魔王": "向晚",
    "心宜": "心宜", "小宜": "心宜", "宜宝": "心宜", "心宜不是心仪": "心宜",
    "思诺": "思诺", "小诺": "思诺", "诺宝": "思诺", "snow": "思诺", "思诺snow": "思诺",
    "全员": "全员", "团": "全员", "asoul": "全员", "a-soul": "全员", "枝江全员": "全员",
}

MEMBER_ORDER = ["嘉然", "贝拉", "乃琳", "向晚", "心宜", "思诺", "全员"]


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_title(title: str) -> str:
    s = (title or "").strip().lower()
    s = _NORM_RE.sub("", s)
    return s


def canonicalize_members(
    raw_members: Any,
    alias_map: Optional[Dict[str, str]] = None,
) -> Tuple[List[str], str]:
    amap = alias_map or DEFAULT_ALIAS_MAP
    tokens: List[str] = []
    if isinstance(raw_members, str):
        parts = re.split(r"[,，、+/&|\s]+", raw_members.strip())
        tokens.extend([p for p in parts if p])
    elif isinstance(raw_members, (list, tuple, set)):
        for item in raw_members:
            if isinstance(item, str):
                parts = re.split(r"[,，、+/&|\s]+", item.strip())
                tokens.extend([p for p in parts if p])

    resolved: List[str] = []
    for tok in tokens:
        canon = amap.get(tok.lower())
        if canon and canon not in resolved:
            resolved.append(canon)

    if not resolved:
        resolved = ["待确认"]

    def _order_key(name: str) -> Tuple[int, str]:
        try:
            return (MEMBER_ORDER.index(name), name)
        except ValueError:
            return (99, name)

    resolved.sort(key=_order_key)
    return resolved, "+".join(resolved)


def _json_loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _days_between(start_date: str, end_date: Optional[str] = None) -> Optional[int]:
    if not start_date or len(start_date) < 10:
        return None
    try:
        d1 = date.fromisoformat(start_date[:10])
        d2 = date.fromisoformat(end_date[:10]) if end_date and len(end_date) >= 10 else date.today()
        return max(0, (d2 - d1).days)
    except Exception:
        return None


def make_bili_url(bvid: str, page: int = 1, start_sec: float = 0.0) -> str:
    bvid = (bvid or "").strip()
    if not bvid:
        return ""
    params: List[str] = []
    if page and page > 1:
        params.append(f"p={int(page)}")
    t = max(0, int(start_sec) - 2) if start_sec and start_sec > 2 else max(0, int(start_sec or 0))
    if t > 0:
        params.append(f"t={t}")
    suffix = ("?" + "&".join(params)) if params else ""
    return f"https://www.bilibili.com/video/{bvid}/{suffix}"


class LedgerDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def init_db(self) -> None:
        sql = SCHEMA_PATH.read_text(encoding="utf-8")
        with self.connect() as conn:
            conn.executescript(sql)

    # ------------------------------------------------------------------
    # Candidates (mined episodes awaiting Gemini Web extraction)
    # ------------------------------------------------------------------
    def upsert_candidates(self, records: Sequence[Dict[str, Any]]) -> Tuple[int, int]:
        """批量写入挖掘候选。返回 (新增数, 已存在跳过数)."""
        inserted = 0
        skipped = 0
        ts = now_iso()
        with self.connect() as conn:
            for r in records:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO candidates (
                        episode_key, bvid, page, pub_date, up_name, video_title,
                        scene_type, hit_start_sec, window_start_sec, window_end_sec,
                        primary_speaker, trigger_keywords, category_hints,
                        priority_score, hit_text, context_json, extract_status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        r["episode_key"],
                        r["bvid"],
                        int(r.get("page", 1)),
                        r["pub_date"],
                        r["up_name"],
                        r.get("video_title", ""),
                        r.get("scene_type", "unknown"),
                        float(r["hit_start_sec"]),
                        float(r["window_start_sec"]),
                        float(r["window_end_sec"]),
                        r.get("primary_speaker", ""),
                        json.dumps(r.get("trigger_keywords", []), ensure_ascii=False),
                        json.dumps(r.get("category_hints", []), ensure_ascii=False),
                        int(r.get("priority_score", 0)),
                        r.get("hit_text", ""),
                        json.dumps(r.get("context", []), ensure_ascii=False),
                        ts,
                        ts,
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
                else:
                    skipped += 1
        return inserted, skipped

    def get_max_candidate_id(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM candidates").fetchone()
        return int(row[0]) if row else 0

    def record_scanned_videos(self, videos: Sequence[Tuple[str, int, str]]) -> int:
        """批量记录已扫描过的语料库场次 (bvid, page, pub_date)."""
        if not videos:
            return 0
        ts = now_iso()
        rows = [(str(bv).strip(), int(pg or 1), str(dt or "").strip(), ts) for bv, pg, dt in videos if str(bv).strip()]
        if not rows:
            return 0
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO scanned_videos (bvid, page, pub_date, scanned_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(bvid, page) DO UPDATE SET
                    pub_date = CASE WHEN excluded.pub_date != '' THEN excluded.pub_date ELSE scanned_videos.pub_date END,
                    scanned_at = excluded.scanned_at
                """,
                rows,
            )
        return len(rows)

    def get_scanned_video_keys(self) -> set[Tuple[str, int]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT bvid, page FROM scanned_videos").fetchall()
        return {(str(r["bvid"]), int(r["page"])) for r in rows}

    def count_scanned_videos(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM scanned_videos").fetchone()
        return int(row[0]) if row else 0

    def list_candidates(
        self,
        *,
        status: Optional[str] = None,
        min_priority: int = 0,
        category_hint: Optional[str] = None,
        member: Optional[str] = None,
        batch_name: Optional[str] = None,
        after_id: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[List[Dict[str, Any]], int]:
        where = ["priority_score >= ?"]
        params: List[Any] = [int(min_priority)]
        if after_id is not None:
            where.append("id > ?")
            params.append(int(after_id))
        if status and status != "all":
            where.append("extract_status = ?")
            params.append(status)
        if batch_name:
            where.append("batch_name = ?")
            params.append(batch_name)
        if member:
            where.append("(up_name = ? OR primary_speaker LIKE ?)")
            params.extend([member, f"%{member}%"])
        if category_hint:
            where.append("category_hints LIKE ?")
            params.append(f'%"{category_hint}"%')

        where_sql = " AND ".join(where)
        with self.connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM candidates WHERE {where_sql}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT * FROM candidates
                WHERE {where_sql}
                ORDER BY priority_score DESC, pub_date DESC, id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, int(limit), int(offset)],
            ).fetchall()
        return [self._row_to_candidate(r) for r in rows], int(total)

    def get_candidate(self, candidate_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id = ?", (int(candidate_id),)).fetchone()
        return self._row_to_candidate(row) if row else None

    def mark_candidates_exported(self, candidate_ids: Sequence[int], batch_name: str) -> int:
        if not candidate_ids:
            return 0
        ts = now_iso()
        placeholders = ",".join("?" for _ in candidate_ids)
        with self.connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE candidates
                SET extract_status = CASE WHEN extract_status = 'pending' THEN 'exported' ELSE extract_status END,
                    batch_name = ?,
                    updated_at = ?
                WHERE id IN ({placeholders})
                """,
                [batch_name, ts, *[int(i) for i in candidate_ids]],
            )
            return int(cur.rowcount)

    def mark_candidate_imported(self, candidate_id: int, raw_json: Dict[str, Any], status: str = "imported") -> None:
        ts = now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE candidates
                SET extract_status = ?, llm_raw_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, json.dumps(raw_json, ensure_ascii=False), ts, int(candidate_id)),
            )

    def list_batches(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT batch_name,
                       COUNT(*) AS total,
                       SUM(CASE WHEN extract_status = 'imported' THEN 1 ELSE 0 END) AS imported,
                       SUM(CASE WHEN extract_status = 'exported' THEN 1 ELSE 0 END) AS waiting,
                       MIN(pub_date) AS min_date,
                       MAX(pub_date) AS max_date,
                       MAX(priority_score) AS max_priority
                FROM candidates
                WHERE batch_name != ''
                GROUP BY batch_name
                ORDER BY batch_name ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _row_to_candidate(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["trigger_keywords"] = _json_loads(d.get("trigger_keywords"), [])
        d["category_hints"] = _json_loads(d.get("category_hints"), [])
        d["context"] = _json_loads(d.pop("context_json", "[]"), [])
        d["bili_url"] = make_bili_url(d["bvid"], d["page"], d["hit_start_sec"])
        return d

    # ------------------------------------------------------------------
    # Ledger Items, Mentions, Fulfillments
    # ------------------------------------------------------------------
    def create_or_merge_item(
        self,
        *,
        members: Any,
        category: str,
        work_title: str,
        status: str = "pending_review",
        promise_strength: str = "casual",
        summary: str = "",
        note: str = "",
        tags: Optional[List[str]] = None,
        aliases: Optional[List[str]] = None,
        source_type: str = "gemini",
        confidence: float = 0.8,
        mention: Optional[Dict[str, Any]] = None,
        fulfillment: Optional[Dict[str, Any]] = None,
        auto_merge: bool = True,
    ) -> Tuple[int, bool]:
        """创建欠账条目，或在 (members_key, norm_title) 相同且 auto_merge=True 时合并为新一条 mention。
        返回 (item_id, was_merged).
        """
        canon_members, members_key = canonicalize_members(members)
        cat_raw = CATEGORY_ALIAS_MAP.get((category or "").strip().lower(), (category or "").strip().lower())
        cat = cat_raw if cat_raw in VALID_CATEGORIES else "other"
        st = status if status in VALID_STATUSES else "pending_review"
        strength = promise_strength if promise_strength in VALID_PROMISE_STRENGTHS else "casual"
        clean_title = (work_title or "").strip() or "未命名欠账"
        norm = normalize_title(clean_title)
        tag_list = [str(t).strip() for t in (tags or []) if str(t).strip()]
        alias_list = [str(a).strip() for a in (aliases or []) if str(a).strip()]
        m_date = (mention or {}).get("pub_date", "") or ""
        ts = now_iso()

        with self.connect() as conn:
            existing_id: Optional[int] = None
            if auto_merge and norm and norm not in ("待补歌名", "待确认", "未命名欠账", "unknown"):
                row = conn.execute(
                    """
                    SELECT id, work_aliases, tags_json, first_promised_date, last_mentioned_date, summary
                    FROM ledger_items
                    WHERE members_key = ? AND norm_title = ? AND status != 'rejected'
                    ORDER BY id ASC LIMIT 1
                    """,
                    (members_key, norm),
                ).fetchone()
                if row:
                    existing_id = int(row["id"])
                    old_aliases = _json_loads(row["work_aliases"], [])
                    for a in alias_list + ([clean_title] if clean_title else []):
                        if a and a not in old_aliases:
                            old_aliases.append(a)
                    old_tags = _json_loads(row["tags_json"], [])
                    for t in tag_list:
                        if t not in old_tags:
                            old_tags.append(t)

                    first_d = row["first_promised_date"] or m_date
                    if m_date and first_d and m_date < first_d:
                        first_d = m_date
                    last_d = row["last_mentioned_date"] or m_date
                    if m_date and (not last_d or m_date > last_d):
                        last_d = m_date
                    new_summary = row["summary"] or summary
                    conn.execute(
                        """
                        UPDATE ledger_items
                        SET work_aliases = ?, tags_json = ?,
                            first_promised_date = ?, last_mentioned_date = ?,
                            summary = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            json.dumps(old_aliases, ensure_ascii=False),
                            json.dumps(old_tags, ensure_ascii=False),
                            first_d,
                            last_d,
                            new_summary,
                            ts,
                            existing_id,
                        ),
                    )

            was_merged = existing_id is not None
            if existing_id is None:
                cur = conn.execute(
                    """
                    INSERT INTO ledger_items (
                        members_json, members_key, category, work_title, norm_title,
                        work_aliases, status, promise_strength,
                        first_promised_date, last_mentioned_date, fulfilled_date,
                        summary, note, tags_json, source_type, confidence, is_public,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        json.dumps(canon_members, ensure_ascii=False),
                        members_key,
                        cat,
                        clean_title,
                        norm,
                        json.dumps(alias_list, ensure_ascii=False),
                        st,
                        strength,
                        m_date,
                        m_date,
                        summary.strip(),
                        note.strip(),
                        json.dumps(tag_list, ensure_ascii=False),
                        source_type,
                        float(confidence),
                        ts,
                        ts,
                    ),
                )
                item_id = int(cur.lastrowid)
            else:
                item_id = existing_id

            if mention:
                m_type = mention.get("mention_type") or ("remind" if was_merged else "origin")
                if m_type not in VALID_MENTION_TYPES:
                    m_type = "origin"
                self._insert_mention_conn(conn, item_id, {**mention, "mention_type": m_type})

            if fulfillment:
                self._insert_fulfillment_conn(conn, item_id, fulfillment)
                self._recompute_item_dates_conn(conn, item_id)

        return item_id, was_merged

    def _insert_mention_conn(self, conn: sqlite3.Connection, item_id: int, m: Dict[str, Any]) -> None:
        ctx = m.get("context_snapshot", [])
        if not isinstance(ctx, str):
            ctx = json.dumps(ctx, ensure_ascii=False)
        conn.execute(
            """
            INSERT OR IGNORE INTO ledger_mentions (
                item_id, candidate_id, mention_type, bvid, page,
                start_sec, end_sec, pub_date, up_name, speaker_name,
                video_title, quote, context_snapshot, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(item_id),
                m.get("candidate_id"),
                m.get("mention_type", "origin"),
                (m.get("bvid") or "").strip(),
                int(m.get("page", 1) or 1),
                float(m.get("start_sec", 0.0) or 0.0),
                float(m.get("end_sec", 0.0) or 0.0),
                (m.get("pub_date") or "").strip(),
                (m.get("up_name") or "").strip(),
                (m.get("speaker_name") or "").strip(),
                (m.get("video_title") or "").strip(),
                (m.get("quote") or "").strip(),
                ctx,
                now_iso(),
            ),
        )

    def _insert_fulfillment_conn(self, conn: sqlite3.Connection, item_id: int, f: Dict[str, Any]) -> int:
        ftype = f.get("fulfill_type", "live_replay")
        if ftype not in VALID_FULFILL_TYPES:
            ftype = "live_replay"
        bvid = (f.get("bvid") or "").strip()
        page = int(f.get("page", 1) or 1)
        start_sec = float(f.get("start_sec", 0.0) or 0.0)
        # 避免同一条成果重复挂接
        dup = conn.execute(
            """
            SELECT id FROM ledger_fulfillments
            WHERE item_id = ? AND bvid = ? AND page = ? AND ABS(start_sec - ?) < 10
            LIMIT 1
            """,
            (int(item_id), bvid, page, start_sec),
        ).fetchone()
        if dup and bvid:
            return int(dup["id"])

        match_source = (f.get("match_source") or "manual").strip()
        if match_source == "manual" and bvid:
            conn.execute(
                """
                DELETE FROM dismissed_fulfillments
                WHERE item_id = ? AND bvid = ? AND page = ? AND start_bucket = ?
                """,
                (int(item_id), bvid, page, int(start_sec // 10)),
            )

        cur = conn.execute(
            """
            INSERT INTO ledger_fulfillments (
                item_id, fulfill_type, bvid, page, start_sec, url,
                title, pub_date, note, match_source, match_score, verified, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(item_id),
                ftype,
                bvid,
                page,
                start_sec,
                (f.get("url") or "").strip(),
                (f.get("title") or "").strip(),
                (f.get("pub_date") or "").strip(),
                (f.get("note") or "").strip(),
                match_source,
                float(f.get("match_score", 1.0) or 1.0),
                1 if f.get("verified", True) else 0,
                now_iso(),
            ),
        )
        return int(cur.lastrowid)

    def _recompute_item_dates_conn(self, conn: sqlite3.Connection, item_id: int) -> None:
        m_row = conn.execute(
            """
            SELECT MIN(NULLIF(pub_date, '')) AS first_d,
                   MAX(NULLIF(pub_date, '')) AS last_d
            FROM ledger_mentions WHERE item_id = ?
            """,
            (int(item_id),),
        ).fetchone()
        f_row = conn.execute(
            """
            SELECT MIN(NULLIF(pub_date, '')) AS ful_d,
                   COUNT(*) AS verified_cnt
            FROM ledger_fulfillments WHERE item_id = ? AND verified = 1
            """,
            (int(item_id),),
        ).fetchone()

        updates: Dict[str, Any] = {"updated_at": now_iso()}
        if m_row and m_row["first_d"]:
            updates["first_promised_date"] = m_row["first_d"]
        if m_row and m_row["last_d"]:
            updates["last_mentioned_date"] = m_row["last_d"]
        if f_row:
            updates["fulfilled_date"] = f_row["ful_d"] or ""

        set_sql = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(
            f"UPDATE ledger_items SET {set_sql} WHERE id = ?",
            [*updates.values(), int(item_id)],
        )

    def update_item(self, item_id: int, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed: Dict[str, Any] = {}
        if "members" in patch and patch["members"] is not None:
            canon_m, m_key = canonicalize_members(patch["members"])
            allowed["members_json"] = json.dumps(canon_m, ensure_ascii=False)
            allowed["members_key"] = m_key
        if "category" in patch and patch["category"] in VALID_CATEGORIES:
            allowed["category"] = patch["category"]
        if "work_title" in patch and patch["work_title"] is not None:
            wt = str(patch["work_title"]).strip()
            if wt:
                allowed["work_title"] = wt
                allowed["norm_title"] = normalize_title(wt)
        if "work_aliases" in patch and patch["work_aliases"] is not None:
            allowed["work_aliases"] = json.dumps(
                [str(x).strip() for x in patch["work_aliases"] if str(x).strip()],
                ensure_ascii=False,
            )
        if "status" in patch and patch["status"] in VALID_STATUSES:
            allowed["status"] = patch["status"]
        if "promise_strength" in patch and patch["promise_strength"] in VALID_PROMISE_STRENGTHS:
            allowed["promise_strength"] = patch["promise_strength"]
        if "first_promised_date" in patch and patch["first_promised_date"] is not None:
            allowed["first_promised_date"] = str(patch["first_promised_date"]).strip()
        if "fulfilled_date" in patch and patch["fulfilled_date"] is not None:
            allowed["fulfilled_date"] = str(patch["fulfilled_date"]).strip()
        if "summary" in patch and patch["summary"] is not None:
            allowed["summary"] = str(patch["summary"]).strip()
        if "note" in patch and patch["note"] is not None:
            allowed["note"] = str(patch["note"]).strip()
        if "tags" in patch and patch["tags"] is not None:
            allowed["tags_json"] = json.dumps(
                [str(x).strip() for x in patch["tags"] if str(x).strip()],
                ensure_ascii=False,
            )
        if "is_public" in patch and patch["is_public"] is not None:
            allowed["is_public"] = 1 if patch["is_public"] else 0

        if not allowed:
            return self.get_item(item_id)

        allowed["updated_at"] = now_iso()
        set_sql = ", ".join(f"{k} = ?" for k in allowed)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE ledger_items SET {set_sql} WHERE id = ?",
                [*allowed.values(), int(item_id)],
            )
        return self.get_item(item_id)

    def delete_item(self, item_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM ledger_items WHERE id = ?", (int(item_id),))
            return cur.rowcount > 0

    def add_mention(self, item_id: int, mention: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            self._insert_mention_conn(conn, item_id, mention)
            self._recompute_item_dates_conn(conn, item_id)
        return self.get_item(item_id)

    def update_mention(
        self,
        mention_id: int,
        patch: Dict[str, Any],
        *,
        context_snapshot: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM ledger_mentions WHERE id = ?", (int(mention_id),)).fetchone()
            if not row:
                return None
            item_id = int(row["item_id"])
            sets: List[str] = []
            params: List[Any] = []
            for field in ("mention_type", "bvid", "pub_date", "up_name", "speaker_name", "video_title", "quote"):
                if field in patch and patch[field] is not None:
                    val = str(patch[field]).strip()
                    if field == "mention_type" and val not in VALID_MENTION_TYPES:
                        continue
                    sets.append(f"{field} = ?")
                    params.append(val)
            if "page" in patch and patch["page"] is not None:
                sets.append("page = ?")
                params.append(max(1, int(patch["page"])))
            if "start_sec" in patch and patch["start_sec"] is not None:
                sets.append("start_sec = ?")
                params.append(max(0.0, float(patch["start_sec"])))
            if "end_sec" in patch and patch["end_sec"] is not None:
                sets.append("end_sec = ?")
                params.append(max(0.0, float(patch["end_sec"])))
            if context_snapshot is not None:
                sets.append("context_snapshot = ?")
                params.append(json.dumps(context_snapshot, ensure_ascii=False))
            if sets:
                params.append(int(mention_id))
                conn.execute(f"UPDATE ledger_mentions SET {', '.join(sets)} WHERE id = ?", params)
                self._recompute_item_dates_conn(conn, item_id)
        return self.get_item(item_id)

    def delete_mention(self, mention_id: int) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT item_id FROM ledger_mentions WHERE id = ?", (int(mention_id),)).fetchone()
            if not row:
                return False
            item_id = int(row["item_id"])
            conn.execute("DELETE FROM ledger_mentions WHERE id = ?", (int(mention_id),))
            self._recompute_item_dates_conn(conn, item_id)
            return True

    def add_fulfillment(
        self,
        item_id: int,
        fulfillment: Dict[str, Any],
        *,
        mark_fulfilled_if_verified: bool = True,
    ) -> int:
        with self.connect() as conn:
            fid = self._insert_fulfillment_conn(conn, item_id, fulfillment)
            if mark_fulfilled_if_verified and fulfillment.get("verified", True):
                conn.execute(
                    """
                    UPDATE ledger_items
                    SET status = CASE WHEN status IN ('owed', 'in_progress', 'pending_review') THEN 'fulfilled' ELSE status END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso(), int(item_id)),
                )
            self._recompute_item_dates_conn(conn, item_id)
        return fid

    def verify_fulfillment(self, fulfillment_id: int, verified: bool = True, auto_mark_fulfilled: bool = True) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT item_id FROM ledger_fulfillments WHERE id = ?", (int(fulfillment_id),)
            ).fetchone()
            if not row:
                return False
            item_id = int(row["item_id"])
            conn.execute(
                "UPDATE ledger_fulfillments SET verified = ? WHERE id = ?",
                (1 if verified else 0, int(fulfillment_id)),
            )
            if verified and auto_mark_fulfilled:
                conn.execute(
                    """
                    UPDATE ledger_items
                    SET status = CASE WHEN status IN ('owed', 'in_progress', 'pending_review') THEN 'fulfilled' ELSE status END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso(), item_id),
                )
            self._recompute_item_dates_conn(conn, item_id)
            return True

    def delete_fulfillment(self, fulfillment_id: int) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT item_id, bvid, page, start_sec FROM ledger_fulfillments WHERE id = ?",
                (int(fulfillment_id),),
            ).fetchone()
            if not row:
                return False
            item_id = int(row["item_id"])
            bvid = (row["bvid"] or "").strip()
            if bvid:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO dismissed_fulfillments (
                        item_id, bvid, page, start_bucket, dismissed_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        bvid,
                        int(row["page"] or 1),
                        int(float(row["start_sec"] or 0.0) // 10),
                        now_iso(),
                    ),
                )
            conn.execute("DELETE FROM ledger_fulfillments WHERE id = ?", (int(fulfillment_id),))
            self._recompute_item_dates_conn(conn, item_id)
            return True

    def get_dismissed_fulfillment_map(self) -> Dict[int, set[Tuple[str, int, int]]]:
        """返回 {item_id: {(bvid, page, start_bucket), ...}}，用于跳过人工已删除的还债线索."""
        out: Dict[int, set[Tuple[str, int, int]]] = {}
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT item_id, bvid, page, start_bucket FROM dismissed_fulfillments"
            ).fetchall()
        for r in rows:
            out.setdefault(int(r["item_id"]), set()).add(
                (str(r["bvid"]), int(r["page"]), int(r["start_bucket"]))
            )
        return out

    def merge_items(self, target_id: int, source_id: int) -> Optional[Dict[str, Any]]:
        """将 source_id 的所有提及证据、还债成果、别名与标签合并到 target_id，并删除 source_id."""
        if target_id == source_id:
            return self.get_item(target_id)
        with self.connect() as conn:
            t_row = conn.execute("SELECT * FROM ledger_items WHERE id = ?", (int(target_id),)).fetchone()
            s_row = conn.execute("SELECT * FROM ledger_items WHERE id = ?", (int(source_id),)).fetchone()
            if not t_row or not s_row:
                return None

            # 迁移 mentions（冲突则跳过）
            s_mentions = conn.execute("SELECT * FROM ledger_mentions WHERE item_id = ?", (int(source_id),)).fetchall()
            for m in s_mentions:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO ledger_mentions (
                        item_id, candidate_id, mention_type, bvid, page,
                        start_sec, end_sec, pub_date, up_name, speaker_name,
                        video_title, quote, context_snapshot, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(target_id), m["candidate_id"], "remind", m["bvid"], m["page"],
                        m["start_sec"], m["end_sec"], m["pub_date"], m["up_name"],
                        m["speaker_name"], m["video_title"], m["quote"],
                        m["context_snapshot"], m["created_at"],
                    ),
                )
            # 迁移 fulfillments 与已删除线索黑名单
            conn.execute(
                "UPDATE ledger_fulfillments SET item_id = ? WHERE item_id = ?",
                (int(target_id), int(source_id)),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO dismissed_fulfillments (
                    item_id, bvid, page, start_bucket, dismissed_at
                )
                SELECT ?, bvid, page, start_bucket, dismissed_at
                FROM dismissed_fulfillments
                WHERE item_id = ?
                """,
                (int(target_id), int(source_id)),
            )
            # 合并 aliases & tags
            aliases = _json_loads(t_row["work_aliases"], [])
            for a in _json_loads(s_row["work_aliases"], []) + [s_row["work_title"]]:
                if a and a != t_row["work_title"] and a not in aliases:
                    aliases.append(a)
            tags = _json_loads(t_row["tags_json"], [])
            for tg in _json_loads(s_row["tags_json"], []):
                if tg not in tags:
                    tags.append(tg)
            conn.execute(
                "UPDATE ledger_items SET work_aliases = ?, tags_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(aliases, ensure_ascii=False), json.dumps(tags, ensure_ascii=False), now_iso(), int(target_id)),
            )
            conn.execute("DELETE FROM ledger_items WHERE id = ?", (int(source_id),))
            self._recompute_item_dates_conn(conn, target_id)
        return self.get_item(target_id)

    def get_item(self, item_id: int, *, include_unverified_fulfillments: bool = True) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM ledger_items WHERE id = ?", (int(item_id),)).fetchone()
            if not row:
                return None
            mentions = conn.execute(
                "SELECT * FROM ledger_mentions WHERE item_id = ? ORDER BY pub_date ASC, start_sec ASC",
                (int(item_id),),
            ).fetchall()
            f_sql = "SELECT * FROM ledger_fulfillments WHERE item_id = ?"
            if not include_unverified_fulfillments:
                f_sql += " AND verified = 1"
            f_sql += " ORDER BY verified DESC, pub_date ASC"
            fulfillments = conn.execute(f_sql, (int(item_id),)).fetchall()
        return self._hydrate_item(row, mentions, fulfillments)

    def query_items(
        self,
        *,
        public_only: bool = True,
        members: Optional[Sequence[str]] = None,
        categories: Optional[Sequence[str]] = None,
        statuses: Optional[Sequence[str]] = None,
        strength: Optional[str] = None,
        q: str = "",
        year: Optional[str] = None,
        has_unverified_fulfillment: bool = False,
        sort: str = "newest",
        limit: int = 50,
        offset: int = 0,
        include_context: bool = True,
    ) -> Tuple[List[Dict[str, Any]], int]:
        where: List[str] = []
        params: List[Any] = []

        if public_only:
            placeholders = ",".join("?" for _ in PUBLIC_STATUSES)
            where.append(f"i.is_public = 1 AND i.status IN ({placeholders})")
            params.extend(PUBLIC_STATUSES)

        if statuses:
            valid_st = [s for s in statuses if s in VALID_STATUSES]
            if valid_st:
                placeholders = ",".join("?" for _ in valid_st)
                where.append(f"i.status IN ({placeholders})")
                params.extend(valid_st)

        if categories:
            valid_cats = [c for c in categories if c in VALID_CATEGORIES]
            if valid_cats:
                placeholders = ",".join("?" for _ in valid_cats)
                where.append(f"i.category IN ({placeholders})")
                params.extend(valid_cats)

        if members:
            sub = []
            for m in members:
                sub.append("i.members_json LIKE ?")
                params.append(f'%"{m}"%')
            if sub:
                where.append("(" + " OR ".join(sub) + ")")

        if strength and strength in VALID_PROMISE_STRENGTHS:
            where.append("i.promise_strength = ?")
            params.append(strength)

        if year and re.fullmatch(r"\d{4}", year.strip()):
            where.append("i.first_promised_date LIKE ?")
            params.append(f"{year.strip()}-%")

        if has_unverified_fulfillment:
            where.append("EXISTS (SELECT 1 FROM ledger_fulfillments lf WHERE lf.item_id = i.id AND lf.verified = 0)")

        if q and q.strip():
            like = f"%{q.strip()}%"
            where.append(
                """(
                    i.work_title LIKE ? OR i.work_aliases LIKE ? OR i.summary LIKE ? OR i.note LIKE ? OR i.tags_json LIKE ?
                    OR EXISTS (SELECT 1 FROM ledger_mentions m WHERE m.item_id = i.id AND (m.quote LIKE ? OR m.video_title LIKE ? OR m.bvid LIKE ?))
                    OR EXISTS (SELECT 1 FROM ledger_fulfillments f WHERE f.item_id = i.id AND (f.title LIKE ? OR f.bvid LIKE ?))
                )"""
            )
            params.extend([like] * 10)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""

        order_map = {
            "newest": "i.first_promised_date DESC, i.id DESC",
            "oldest": "CASE WHEN i.first_promised_date = '' THEN 1 ELSE 0 END ASC, i.first_promised_date ASC, i.id ASC",
            "most_mentioned": "mention_count DESC, i.first_promised_date DESC",
            "recently_fulfilled": "CASE WHEN i.fulfilled_date = '' THEN 1 ELSE 0 END ASC, i.fulfilled_date DESC, i.id DESC",
            "confidence": "i.confidence DESC, i.first_promised_date DESC",
        }
        order_sql = order_map.get(sort, order_map["newest"])

        with self.connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM ledger_items i {where_sql}", params
            ).fetchone()[0]

            rows = conn.execute(
                f"""
                SELECT i.*,
                       (SELECT COUNT(*) FROM ledger_mentions m WHERE m.item_id = i.id) AS mention_count
                FROM ledger_items i
                {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                [*params, int(limit), int(offset)],
            ).fetchall()

            item_ids = [int(r["id"]) for r in rows]
            mentions_by_item: Dict[int, List[sqlite3.Row]] = {i: [] for i in item_ids}
            fulfill_by_item: Dict[int, List[sqlite3.Row]] = {i: [] for i in item_ids}
            if item_ids:
                ph = ",".join("?" for _ in item_ids)
                for m in conn.execute(
                    f"SELECT * FROM ledger_mentions WHERE item_id IN ({ph}) ORDER BY pub_date ASC, start_sec ASC",
                    item_ids,
                ).fetchall():
                    mentions_by_item[int(m["item_id"])].append(m)

                f_cond = "AND verified = 1" if public_only else ""
                for f in conn.execute(
                    f"SELECT * FROM ledger_fulfillments WHERE item_id IN ({ph}) {f_cond} ORDER BY verified DESC, pub_date ASC",
                    item_ids,
                ).fetchall():
                    fulfill_by_item[int(f["item_id"])].append(f)

        items = [
            self._hydrate_item(
                r,
                mentions_by_item.get(int(r["id"]), []),
                fulfill_by_item.get(int(r["id"]), []),
                include_context=include_context,
            )
            for r in rows
        ]
        return items, int(total)

    @staticmethod
    def _hydrate_item(
        row: sqlite3.Row,
        mentions: Sequence[sqlite3.Row],
        fulfillments: Sequence[sqlite3.Row],
        *,
        include_context: bool = True,
    ) -> Dict[str, Any]:
        members = _json_loads(row["members_json"], [])
        first_d = row["first_promised_date"] or ""
        ful_d = row["fulfilled_date"] or ""
        status = row["status"]

        days_owed: Optional[int] = None
        days_to_fulfill: Optional[int] = None
        if status in ("fulfilled", "partial") and first_d and ful_d:
            days_to_fulfill = _days_between(first_d, ful_d)
        elif status in ("owed", "in_progress") and first_d:
            days_owed = _days_between(first_d)

        m_list = []
        for m in mentions:
            md = dict(m)
            if include_context:
                md["context_snapshot"] = _json_loads(md.get("context_snapshot"), [])
            else:
                md.pop("context_snapshot", None)
            md["bili_url"] = make_bili_url(md.get("bvid", ""), md.get("page", 1), md.get("start_sec", 0.0))
            m_list.append(md)

        f_list = []
        for f in fulfillments:
            fd = dict(f)
            fd["verified"] = bool(fd.get("verified"))
            fd["bili_url"] = fd.get("url") or make_bili_url(fd.get("bvid", ""), fd.get("page", 1), fd.get("start_sec", 0.0))
            f_list.append(fd)

        return {
            "id": int(row["id"]),
            "members": members,
            "members_key": row["members_key"],
            "category": row["category"],
            "work_title": row["work_title"],
            "work_aliases": _json_loads(row["work_aliases"], []),
            "status": status,
            "promise_strength": row["promise_strength"],
            "first_promised_date": first_d,
            "last_mentioned_date": row["last_mentioned_date"] or first_d,
            "fulfilled_date": ful_d,
            "days_owed": days_owed,
            "days_to_fulfill": days_to_fulfill,
            "summary": row["summary"] or "",
            "note": row["note"] or "",
            "tags": _json_loads(row["tags_json"], []),
            "source_type": row["source_type"],
            "confidence": float(row["confidence"] or 0.0),
            "is_public": bool(row["is_public"]),
            "mention_count": len(m_list),
            "mentions": m_list,
            "fulfillments": f_list,
            "verified_fulfillment_count": sum(1 for f in f_list if f["verified"]),
            "unverified_fulfillment_count": sum(1 for f in f_list if not f["verified"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # ------------------------------------------------------------------
    # Stats & Static Snapshot Export
    # ------------------------------------------------------------------
    def get_stats(self, *, include_admin: bool = False) -> Dict[str, Any]:
        with self.connect() as conn:
            pub_ph = ",".join("?" for _ in PUBLIC_STATUSES)
            rows = conn.execute(
                f"SELECT id, members_json, category, status, work_title, first_promised_date, fulfilled_date FROM ledger_items WHERE is_public = 1 AND status IN ({pub_ph})",
                PUBLIC_STATUSES,
            ).fetchall()

            status_counts = {s: 0 for s in PUBLIC_STATUSES}
            cat_counts = {c: 0 for c in VALID_CATEGORIES}
            member_stats: Dict[str, Dict[str, int]] = {
                m: {"total": 0, "owed": 0, "in_progress": 0, "fulfilled": 0, "partial": 0, "cancelled": 0}
                for m in ["嘉然", "贝拉", "乃琳", "向晚", "心宜", "思诺"]
            }

            oldest_owed: List[Dict[str, Any]] = []
            for r in rows:
                st = r["status"]
                cat = r["category"]
                status_counts[st] = status_counts.get(st, 0) + 1
                cat_counts[cat] = cat_counts.get(cat, 0) + 1

                members = _json_loads(r["members_json"], [])
                for m in members:
                    if m in member_stats:
                        member_stats[m]["total"] += 1
                        member_stats[m][st] = member_stats[m].get(st, 0) + 1

                if st in ("owed", "in_progress") and r["first_promised_date"]:
                    d = _days_between(r["first_promised_date"])
                    if d is not None:
                        oldest_owed.append(
                            {
                                "id": int(r["id"]),
                                "members": members,
                                "category": cat,
                                "work_title": r["work_title"],
                                "first_promised_date": r["first_promised_date"],
                                "days_owed": d,
                            }
                        )

            oldest_owed.sort(key=lambda x: (-x["days_owed"], x["first_promised_date"]))

            member_board = []
            for m, st_d in member_stats.items():
                denom = st_d["total"]
                rate = round((st_d["fulfilled"] + 0.5 * st_d["partial"]) / denom * 100, 1) if denom > 0 else 0.0
                member_board.append({"name": m, **st_d, "fulfillment_rate": rate})

            total_public = len(rows)
            overall_rate = (
                round((status_counts["fulfilled"] + 0.5 * status_counts["partial"]) / total_public * 100, 1)
                if total_public > 0
                else 0.0
            )

            result: Dict[str, Any] = {
                "total_items": total_public,
                "status_counts": status_counts,
                "category_counts": cat_counts,
                "overall_fulfillment_rate": overall_rate,
                "member_board": member_board,
                "oldest_owed": oldest_owed,
                "generated_at": now_iso(),
            }

            if include_admin:
                cand_rows = conn.execute(
                    "SELECT extract_status, COUNT(*) AS cnt FROM candidates GROUP BY extract_status"
                ).fetchall()
                cand_counts = {r["extract_status"]: int(r["cnt"]) for r in cand_rows}
                pending_rev = conn.execute(
                    "SELECT COUNT(*) FROM ledger_items WHERE status = 'pending_review'"
                ).fetchone()[0]
                rejected_cnt = conn.execute(
                    "SELECT COUNT(*) FROM ledger_items WHERE status = 'rejected'"
                ).fetchone()[0]
                unverified_f = conn.execute(
                    "SELECT COUNT(*) FROM ledger_fulfillments WHERE verified = 0"
                ).fetchone()[0]
                works_cnt = conn.execute("SELECT COUNT(*) FROM member_works").fetchone()[0]
                result["admin"] = {
                    "candidates_total": sum(cand_counts.values()),
                    "candidates_by_status": cand_counts,
                    "pending_review_items": int(pending_rev),
                    "rejected_items": int(rejected_cnt),
                    "unverified_fulfillments": int(unverified_f),
                    "cached_member_works": int(works_cnt),
                    "batches": self.list_batches(),
                }
        return result

    def log_import_run(
        self,
        *,
        source_name: str,
        total_records: int,
        valid_promises: int,
        created_items: int,
        merged_items: int,
        rejected_count: int,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO import_runs (
                    source_name, total_records, valid_promises,
                    created_items, merged_items, rejected_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_name,
                    int(total_records),
                    int(valid_promises),
                    int(created_items),
                    int(merged_items),
                    int(rejected_count),
                    now_iso(),
                ),
            )

    def upsert_member_works(self, works: Sequence[Dict[str, Any]]) -> int:
        ts = now_iso()
        cnt = 0
        with self.connect() as conn:
            for w in works:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO member_works (
                        bvid, uid, member_name, title, description,
                        pub_date, duration_sec, is_replay, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        w["bvid"],
                        int(w.get("uid", 0)),
                        w.get("member_name", ""),
                        w.get("title", ""),
                        w.get("description", ""),
                        w.get("pub_date", ""),
                        int(w.get("duration_sec", 0)),
                        1 if w.get("is_replay") else 0,
                        ts,
                    ),
                )
                cnt += 1
        return cnt

    def export_public_snapshot(
        self,
        output_path: Path,
        meta: Dict[str, Any],
        *,
        project_root: Optional[Path] = None,
    ) -> Dict[str, Any]:
        import os

        from .announcements import load_announcements
        from .config import PROJECT_ROOT

        root_dir = project_root or PROJECT_ROOT
        items, total = self.query_items(public_only=True, sort="newest", limit=50000, offset=0)
        stats = self.get_stats(include_admin=False)
        payload = {
            "version": 1,
            "generated_at": now_iso(),
            "meta": meta,
            "stats": stats,
            "announcements": load_announcements(root_dir),
            "total": total,
            "items": items,
        }
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, output_path)
        return payload
