"""与《枝江数据库》的只读实时字幕联动模块.

当《枝江数据库》(zhijiang_subtitles.db) 中的字幕正文、发言人或换源映射被修正后，
记账本无需重新导入或重建索引，即可通过文件 mtime/size 感知变动并在毫秒内实时展示最新字幕：
  1. 详情弹窗的「前后字幕上下文」直接只读查询 zhijiang_subtitles.db（不可用时降级回退快照）。
  2. 列表卡片与时间线的「主播原话 (quote)」自动比对缓存快照与源库最新字幕，对被修正的字词实时打补丁。

安全保证：始终以 SQLite URI `mode=ro` + `PRAGMA query_only = ON` 打开源数据库，零写入。
"""

from __future__ import annotations

import difflib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .db import LedgerDB
from .miner import open_corpus_readonly


def _db_fingerprint(path: Optional[Path]) -> Tuple[int, int, int, int]:
    """返回 (db_mtime_ns, db_size, wal_mtime_ns, wal_size)，用于毫秒级感知 SQLite WAL 写入."""
    if not path:
        return (0, 0, 0, 0)
    try:
        st = path.stat()
        db_m, db_s = st.st_mtime_ns, st.st_size
    except OSError:
        return (0, 0, 0, 0)
    wal = Path(str(path) + "-wal")
    try:
        wst = wal.stat()
        wal_m, wal_s = wst.st_mtime_ns, wst.st_size
    except OSError:
        wal_m, wal_s = 0, 0
    return (db_m, db_s, wal_m, wal_s)


def _apply_line_patch_to_quote(quote: str, old_text: str, new_text: str) -> str:
    """将源库中单行字幕的纠错变更安全同步到记账本原话摘录 quote."""
    if not quote or not old_text or not new_text or old_text == new_text:
        return quote
    if old_text in quote:
        return quote.replace(old_text, new_text)

    # 若 quote 对原句做了轻微省略或去标点，按最小变更片段 + 前后 2 字锚点精准替换
    sm = difflib.SequenceMatcher(None, old_text, new_text)
    patched = quote
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "replace":
            continue
        a = max(0, i1 - 2)
        b = min(len(old_text), i2 + 2)
        src_seg = old_text[a:b]
        dst_seg = old_text[a:i1] + new_text[j1:j2] + old_text[i2:b]
        if len(src_seg) >= 2 and src_seg != dst_seg and src_seg in patched:
            patched = patched.replace(src_seg, dst_seg, 1)
    return patched


def _resolve_bvid_replacement(
    corpus_conn: sqlite3.Connection, bvid: str, page: int
) -> Tuple[str, int]:
    """若主库存在 video_replacements 换源映射，自动跳转到新 BV / 分 P."""
    try:
        row = corpus_conn.execute(
            """
            SELECT target_bvid, target_page
            FROM video_replacements
            WHERE source_bvid = ? AND (source_page IS NULL OR source_page = ?)
            ORDER BY CASE WHEN source_page = ? THEN 0 ELSE 1 END
            LIMIT 1
            """,
            (bvid, int(page), int(page)),
        ).fetchone()
        if row and row["target_bvid"]:
            new_bvid = str(row["target_bvid"]).strip()
            new_page = int(row["target_page"]) if row["target_page"] is not None else int(page)
            return new_bvid, new_page
    except sqlite3.OperationalError:
        pass
    return bvid, int(page)


def fetch_live_context_for_mention(
    corpus_db_path: Optional[Path],
    bvid: str,
    page: int,
    start_sec: float,
    *,
    before_sec: float = 45.0,
    after_sec: float = 25.0,
    fallback_snapshot: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """实时只读拉取某条 mention 的前后字幕上下文，返回 (lines, is_live)."""
    bv = (bvid or "").strip()
    if not bv or not corpus_db_path or not corpus_db_path.exists():
        return (list(fallback_snapshot or []), False)
    try:
        conn = open_corpus_readonly(corpus_db_path)
    except Exception:
        return (list(fallback_snapshot or []), False)
    try:
        eff_bvid, eff_page = _resolve_bvid_replacement(conn, bv, int(page or 1))
        rows = conn.execute(
            """
            SELECT start_sec, speaker_name, content
            FROM subtitles
            WHERE bvid = ? AND page = ? AND is_visible = 1
              AND start_sec BETWEEN ? AND ?
            ORDER BY start_sec ASC
            """,
            (eff_bvid, eff_page, max(0.0, float(start_sec) - before_sec), float(start_sec) + after_sec),
        ).fetchall()
        if not rows:
            return (list(fallback_snapshot or []), False)
        lines = [
            {
                "t": round(float(r["start_sec"]), 1),
                "speaker": r["speaker_name"] or "",
                "text": r["content"] or "",
                "is_hit": abs(float(r["start_sec"]) - float(start_sec)) <= 3.0,
            }
            for r in rows
        ]
        return (lines, True)
    except Exception:
        return (list(fallback_snapshot or []), False)
    finally:
        conn.close()


def _compute_live_quote_for_mention(
    quote: str,
    snapshot: Sequence[Dict[str, Any]],
    live_rows: Sequence[sqlite3.Row],
) -> str:
    if not quote or not snapshot or not live_rows:
        return quote
    live_by_t: Dict[float, str] = {}
    live_list: List[Tuple[float, str]] = []
    for r in live_rows:
        t = round(float(r["start_sec"]), 1)
        txt = (r["content"] or "").strip()
        live_by_t[t] = txt
        live_list.append((t, txt))

    patched = quote
    for s in snapshot:
        old_t = (s.get("text") or "").strip()
        if not old_t:
            continue
        t = round(float(s.get("t", 0.0) or 0.0), 1)
        new_t = live_by_t.get(t)
        if new_t is None:
            # 兼容用户微调起始秒数 ±0.5s 的情况
            best_txt: Optional[str] = None
            best_diff = 0.6
            for lt, ltxt in live_list:
                diff = abs(lt - t)
                if diff < best_diff:
                    best_diff = diff
                    best_txt = ltxt
            new_t = best_txt
        if new_t and new_t != old_t:
            patched = _apply_line_patch_to_quote(patched, old_t, new_t)
    return patched


class LiveSubtitleOverlay:
    """带文件指纹自动失效缓存的实时字幕联动层（零写入、高并发安全、毫秒级响应）."""

    def __init__(self, ledger_db: LedgerDB, corpus_db_path: Optional[Path]) -> None:
        self.ledger_db = ledger_db
        self.corpus_db_path = corpus_db_path
        self._lock = threading.Lock()
        self._fp: Optional[Tuple[Tuple[int, int, int, int], Tuple[int, int, int, int]]] = None
        self._quote_overrides: Dict[int, str] = {}
        self._stats_fp: Optional[Tuple[int, int, int, int]] = None
        self._stats_cache: Optional[Dict[str, Any]] = None

    def get_cached_public_stats(self) -> Dict[str, Any]:
        """按 ledger.db 文件指纹缓存公网统计结果，数据变更即时刷新."""
        fp = _db_fingerprint(self.ledger_db.db_path)
        with self._lock:
            if self._stats_cache is not None and self._stats_fp == fp:
                return self._stats_cache
        stats = self.ledger_db.get_stats(include_admin=False)
        with self._lock:
            self._stats_fp = fp
            self._stats_cache = stats
        return stats

    def _ensure_quote_overrides(self) -> Dict[int, str]:
        if not self.corpus_db_path or not self.corpus_db_path.exists():
            return {}
        cur_fp = (_db_fingerprint(self.ledger_db.db_path), _db_fingerprint(self.corpus_db_path))
        with self._lock:
            if self._fp == cur_fp:
                return self._quote_overrides

        overrides: Dict[int, str] = {}
        try:
            with self.ledger_db.connect() as lconn:
                m_rows = lconn.execute(
                    """
                    SELECT m.id, m.bvid, m.page, m.start_sec, m.quote, m.context_snapshot
                    FROM ledger_mentions m
                    JOIN ledger_items i ON i.id = m.item_id
                    WHERE i.is_public = 1
                      AND i.status IN ('owed', 'in_progress', 'fulfilled', 'partial', 'cancelled')
                      AND m.bvid != ''
                    """
                ).fetchall()
            if m_rows:
                cconn = open_corpus_readonly(self.corpus_db_path)
                try:
                    # 缓存 (bvid, page) 换源结果避免重复查询
                    rep_cache: Dict[Tuple[str, int], Tuple[str, int]] = {}
                    for r in m_rows:
                        snap_raw = r["context_snapshot"]
                        if not snap_raw or snap_raw == "[]":
                            continue
                        try:
                            snap = json.loads(snap_raw)
                        except Exception:
                            continue
                        if not snap:
                            continue
                        key = (str(r["bvid"]).strip(), int(r["page"] or 1))
                        if key not in rep_cache:
                            rep_cache[key] = _resolve_bvid_replacement(cconn, key[0], key[1])
                        eff_bvid, eff_page = rep_cache[key]
                        start_sec = float(r["start_sec"] or 0.0)
                        live_rows = cconn.execute(
                            """
                            SELECT start_sec, content
                            FROM subtitles
                            WHERE bvid = ? AND page = ? AND is_visible = 1
                              AND start_sec BETWEEN ? AND ?
                            ORDER BY start_sec ASC
                            """,
                            (eff_bvid, eff_page, max(0.0, start_sec - 45.0), start_sec + 25.0),
                        ).fetchall()
                        orig_quote = r["quote"] or ""
                        patched = _compute_live_quote_for_mention(orig_quote, snap, live_rows)
                        if patched != orig_quote:
                            overrides[int(r["id"])] = patched
                finally:
                    cconn.close()
        except Exception:
            # 若源库短暂不可读，优雅降级不阻断接口
            return {}

        with self._lock:
            self._fp = cur_fp
            self._quote_overrides = overrides
        return overrides

    def apply_live_quotes_to_items(self, items: Sequence[Dict[str, Any]]) -> None:
        """为列表或单条账目的所有 mentions 实时覆盖已被主库修正的原话."""
        overrides = self._ensure_quote_overrides()
        if not overrides:
            return
        for it in items:
            for m in it.get("mentions") or []:
                mid = m.get("id")
                if mid in overrides:
                    m["quote"] = overrides[mid]

    def enrich_item_live(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """详情页接口：实时同步 quote，并直接从《枝江数据库》拉取最新前后字幕上下文."""
        self.apply_live_quotes_to_items([item])
        if not self.corpus_db_path or not self.corpus_db_path.exists():
            return item
        for m in item.get("mentions") or []:
            bv = (m.get("bvid") or "").strip()
            if not bv:
                continue
            live_lines, is_live = fetch_live_context_for_mention(
                self.corpus_db_path,
                bv,
                int(m.get("page") or 1),
                float(m.get("start_sec") or 0.0),
                fallback_snapshot=m.get("context_snapshot") or [],
            )
            m["context_snapshot"] = live_lines
            m["context_live"] = is_live
        return item
