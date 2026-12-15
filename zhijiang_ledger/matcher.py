"""还债成果自动匹配器 + B 站 BV 元数据查询工具.

两条匹配通路：
1. 只读检索《枝江数据库》后续回放场次（视频标题、简介 extra_meta、字幕 FTS5），定位直播现场还债线索；
2. 匹配本地缓存的成员常规投稿（member_works），并支持在后台贴入任意 BV 号一键拉取标题与发布日期。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import httpx

from .db import LedgerDB, normalize_title
from .miner import build_fts_phrase, open_corpus_readonly

_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_FULFILL_CUES = ("♪", "还债", "交作业", "上次答应", "上次记账", "唱完了", "跳完了", "给你们唱", "给你们跳", "清唱", "翻跳", "翻唱")


def extract_bvid(raw: str) -> str:
    m = _BVID_RE.search(raw or "")
    return m.group(1) if m else ""


def lookup_bvid_info(raw_bvid_or_url: str, timeout: float = 10.0) -> Dict[str, Any]:
    """调用 B 站公开视频详情接口，输入 BV 号或链接即可自动回填标题、UP 主、发布日期与时长."""
    bvid = extract_bvid(raw_bvid_or_url)
    if not bvid:
        raise ValueError("无法识别有效的 BV 号（格式应为 BVxxxxxxxxxx）")

    url = "https://api.bilibili.com/x/web-interface/view"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36",
        "Referer": "https://www.bilibili.com/",
    }
    resp = httpx.get(url, params={"bvid": bvid}, headers=headers, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("code") != 0 or not payload.get("data"):
        raise ValueError(f"B 站接口返回异常: {payload.get('message', 'unknown')}")

    d = payload["data"]
    pub_ts = int(d.get("pubdate", 0) or 0)
    pub_date = (
        datetime.fromtimestamp(pub_ts, tz=timezone.utc).strftime("%Y-%m-%d")
        if pub_ts > 0
        else ""
    )
    owner = d.get("owner") or {}
    return {
        "bvid": bvid,
        "title": d.get("title", ""),
        "pub_date": pub_date,
        "duration_sec": int(d.get("duration", 0) or 0),
        "owner_name": owner.get("name", ""),
        "owner_uid": int(owner.get("mid", 0) or 0),
        "desc": (d.get("desc") or "")[:300],
        "url": f"https://www.bilibili.com/video/{bvid}/",
    }


def match_fulfillments_from_corpus(
    corpus_db_path: Path,
    ledger_db: LedgerDB,
    *,
    item_ids: Optional[Sequence[int]] = None,
    max_per_item: int = 3,
) -> Dict[str, Any]:
    """对尚未还清的欠账项，在《枝江数据库》中只读检索记账日期之后的直播回放线索，写入未确认成果候选."""
    if item_ids:
        items = [it for i in item_ids if (it := ledger_db.get_item(int(i))) is not None]
    else:
        items, _ = ledger_db.query_items(
            public_only=False,
            statuses=["owed", "in_progress", "pending_review", "partial"],
            limit=5000,
        )

    conn = open_corpus_readonly(corpus_db_path)
    dismissed_by_item = ledger_db.get_dismissed_fulfillment_map()
    checked = 0
    matched_clues = 0
    added_clues: List[Dict[str, Any]] = []
    try:
        for item in items:
            title = (item.get("work_title") or "").strip()
            norm = normalize_title(title)
            if len(norm) < 2 or "待补" in title or "未命名" in title:
                continue
            checked += 1

            first_date = item.get("first_promised_date") or "2020-01-01"
            members: List[str] = [m for m in item.get("members", []) if m not in ("全员", "待确认")]
            search_terms = [title] + [a for a in item.get("work_aliases", []) if len(normalize_title(a)) >= 2]
            search_terms = list(dict.fromkeys(search_terms))[:3]

            # 排除已是“记账/催账”证据的时间点，避免把催账片段误报为还债线索
            mention_points = [
                (m.get("bvid", ""), int(m.get("page", 1) or 1), float(m.get("start_sec", 0.0) or 0.0))
                for m in item.get("mentions", [])
                if m.get("bvid")
            ]

            def _is_existing_mention(bv: str, pg: int, sec: float) -> bool:
                return any(mb == bv and mp == pg and abs(ms - sec) <= 120.0 for mb, mp, ms in mention_points)

            candidates_found: List[Dict[str, Any]] = []
            seen_bv: set[str] = set()

            # 1) 查视频标题 & 简介（很多录播标题/简介带歌单和节目单）
            for term in search_terms:
                like = f"%{term}%"
                v_rows = conn.execute(
                    """
                    SELECT bvid, page, title, pub_date, up_name
                    FROM videos
                    WHERE is_visible = 1 AND pub_date >= ?
                      AND (title LIKE ? OR part_title LIKE ? OR extra_meta LIKE ?)
                    ORDER BY pub_date ASC
                    LIMIT 6
                    """,
                    (first_date, like, like, like),
                ).fetchall()
                for vr in v_rows:
                    if members and vr["up_name"] not in members:
                        continue
                    # 排除已是“记账/催账”证据的同一场回放，避免把立账当场误报为还债线索
                    if any(mb == vr["bvid"] and mp == int(vr["page"]) for mb, mp, _ in mention_points):
                        continue
                    key = f"{vr['bvid']}:{vr['page']}"
                    if key in seen_bv:
                        continue
                    seen_bv.add(key)
                    candidates_found.append(
                        {
                            "fulfill_type": "live_replay",
                            "bvid": vr["bvid"],
                            "page": int(vr["page"]),
                            "start_sec": 0.0,
                            "title": vr["title"] or f"{vr['pub_date']} {vr['up_name']}回放",
                            "pub_date": vr["pub_date"],
                            "note": f"回放标题/简介命中《{term}》",
                            "match_source": "auto_corpus",
                            "match_score": 0.85,
                            "verified": False,
                        }
                    )

            # 2) 查字幕 FTS5 命中（在记账日期之后；要求命中还债/演唱信号词以防日常闲聊误报）
            for term in search_terms:
                tnorm = normalize_title(term)
                if len(tnorm) < 3:
                    continue
                fts_q = build_fts_phrase(term)
                if not fts_q:
                    continue
                s_rows = conn.execute(
                    """
                    SELECT s.bvid, s.page, s.pub_date, s.up_name, s.speaker_name, s.start_sec, s.content
                    FROM subtitles_fts f
                    JOIN subtitles s ON s.id = f.rowid
                    WHERE subtitles_fts MATCH ? AND s.is_visible = 1
                      AND s.pub_date > ?
                    ORDER BY s.pub_date ASC, s.start_sec ASC
                    LIMIT 15
                    """,
                    (fts_q, first_date),
                ).fetchall()
                for sr in s_rows:
                    spk = sr["speaker_name"] or sr["up_name"]
                    if members and not any(m in spk or m == sr["up_name"] for m in members):
                        continue
                    if _is_existing_mention(sr["bvid"], int(sr["page"]), float(sr["start_sec"])):
                        continue
                    content = sr["content"] or ""
                    has_strong_cue = any(cue in content for cue in _FULFILL_CUES if cue != "♪")
                    has_sing_cue = "♪" in content
                    if not has_strong_cue:
                        # 纯 ♪ 歌词命中要求标题足够具区分度，避免 heart / girls / 千纸鹤(好运来) 等泛词误报
                        min_len = 7 if tnorm.isascii() else 4
                        if not has_sing_cue or len(tnorm) < min_len:
                            continue
                    key = f"{sr['bvid']}:{sr['page']}:{int(sr['start_sec'] // 120)}"
                    if key in seen_bv:
                        continue
                    seen_bv.add(key)
                    score = 0.82 if ("还债" in content or has_sing_cue) else 0.78
                    vrow = conn.execute(
                        "SELECT title FROM videos WHERE bvid = ? AND page = ? LIMIT 1",
                        (sr["bvid"], int(sr["page"])),
                    ).fetchone()
                    candidates_found.append(
                        {
                            "fulfill_type": "live_replay",
                            "bvid": sr["bvid"],
                            "page": int(sr["page"]),
                            "start_sec": float(sr["start_sec"]),
                            "title": (vrow["title"] if vrow else "") or f"{sr['pub_date']} 直播片段",
                            "pub_date": sr["pub_date"],
                            "note": f"字幕提及: 「{content[:60]}」",
                            "match_source": "auto_corpus",
                            "match_score": score,
                            "verified": False,
                        }
                    )

            existing_keys = {
                (f.get("bvid", ""), int(f.get("page", 1) or 1), int(float(f.get("start_sec", 0) or 0) // 10))
                for f in item.get("fulfillments", [])
            }
            existing_keys |= dismissed_by_item.get(int(item["id"]), set())
            candidates_found.sort(key=lambda x: (-x["match_score"], x["pub_date"]))
            added_for_item = 0
            for cf in candidates_found:
                if added_for_item >= max_per_item:
                    break
                ckey = (cf.get("bvid", ""), int(cf.get("page", 1) or 1), int(float(cf.get("start_sec", 0) or 0) // 10))
                if ckey in existing_keys:
                    continue
                existing_keys.add(ckey)
                ledger_db.add_fulfillment(int(item["id"]), cf, mark_fulfilled_if_verified=False)
                matched_clues += 1
                added_for_item += 1
                if len(added_clues) < 60:
                    added_clues.append(
                        {
                            "item_id": int(item["id"]),
                            "work_title": title,
                            "members": item.get("members", []),
                            "pub_date": cf.get("pub_date", ""),
                            "bvid": cf.get("bvid", ""),
                            "page": int(cf.get("page", 1) or 1),
                            "start_sec": float(cf.get("start_sec", 0.0) or 0.0),
                            "video_title": cf.get("title", ""),
                            "note": cf.get("note", ""),
                            "match_score": cf.get("match_score", 0.0),
                        }
                    )

    finally:
        conn.close()

    # 3) 同时比对本地缓存的 member_works（正式投稿）
    works_matched = match_fulfillments_from_member_works(ledger_db, items)
    return {
        "checked_items": checked,
        "corpus_clues_added": matched_clues,
        "official_work_clues_added": works_matched,
        "added_clues": added_clues,
    }


def match_fulfillments_from_member_works(
    ledger_db: LedgerDB,
    items: Optional[Sequence[Dict[str, Any]]] = None,
) -> int:
    """用已缓存的成员常规投稿表匹配欠账项."""
    if items is None:
        items, _ = ledger_db.query_items(
            public_only=False,
            statuses=["owed", "in_progress", "pending_review", "partial"],
            limit=5000,
        )
    with ledger_db.connect() as conn:
        works = [dict(r) for r in conn.execute("SELECT * FROM member_works WHERE is_replay = 0").fetchall()]
    if not works:
        return 0

    dismissed_by_item = ledger_db.get_dismissed_fulfillment_map()
    added = 0
    for item in items:
        norm = normalize_title(item.get("work_title", ""))
        if len(norm) < 2:
            continue
        first_date = item.get("first_promised_date") or ""
        members = set(item.get("members", []))
        existing_keys = {
            (f.get("bvid", ""), int(f.get("page", 1) or 1), int(float(f.get("start_sec", 0) or 0) // 10))
            for f in item.get("fulfillments", [])
        }
        existing_keys |= dismissed_by_item.get(int(item["id"]), set())
        for w in works:
            if first_date and w["pub_date"] and w["pub_date"] < first_date:
                continue
            if members and "全员" not in members and w["member_name"] and w["member_name"] not in members:
                continue
            ckey = (w["bvid"], 1, 0)
            if ckey in existing_keys:
                continue
            w_norm = normalize_title(w["title"] + " " + w.get("description", ""))
            if norm in w_norm:
                existing_keys.add(ckey)
                ledger_db.add_fulfillment(
                    int(item["id"]),
                    {
                        "fulfill_type": "official_video",
                        "bvid": w["bvid"],
                        "page": 1,
                        "start_sec": 0.0,
                        "title": w["title"],
                        "pub_date": w["pub_date"],
                        "note": "自动匹配成员正式投稿",
                        "match_source": "auto_bili_upload",
                        "match_score": 0.92,
                        "verified": False,
                    },
                    mark_fulfilled_if_verified=False,
                )
                added += 1
    return added
