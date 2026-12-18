"""只读语料挖掘引擎：从《枝江数据库》高速召回全品类“已记账 / 立 Flag / 欠账”候选上下文窗口.

安全保证：始终使用 SQLite URI `mode=ro` + `PRAGMA query_only = ON` 打开源数据库，
对《枝江数据库》零写入、零锁表、零结构改动。
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from .db import LedgerDB

_TOKEN_RE = re.compile(
    r"[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af]|[A-Za-z0-9]+"
)


def tokenize_for_fts(text: str) -> str:
    return " ".join(m.group(0).lower() for m in _TOKEN_RE.finditer(text or ""))


def build_fts_phrase(phrase: str) -> str:
    tok = tokenize_for_fts(phrase)
    if not tok:
        return ""
    return f'"{tok}"'


def open_corpus_readonly(corpus_db_path: Path) -> sqlite3.Connection:
    p = Path(corpus_db_path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"找不到《枝江数据库》只读源文件: {p}")
    # Windows 路径转为标准 file:/// URI 并强制 mode=ro
    uri_path = quote(p.as_posix(), safe="/:")
    uri = f"file:///{uri_path.lstrip('/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    return conn


@dataclass(frozen=True)
class TriggerRule:
    keyword: str
    weight: int
    category_hint: str
    tier: str


# 全品类欠账召回词典（按信号强度分级，高优先级会优先排入 Gemini 靠前批次）
TRIGGER_RULES: Tuple[TriggerRule, ...] = (
    # Tier 1：最直接的“记账 / 欠账 / 立 Flag”显式词
    TriggerRule("记账", 100, "general", "tier1"),
    TriggerRule("以记账", 95, "general", "tier1"),      # ASR 常见同音误差（已记账 -> 以记账）
    TriggerRule("欠账", 100, "general", "tier1"),
    TriggerRule("欠下来", 92, "general", "tier1"),
    TriggerRule("欠下", 88, "general", "tier1"),
    TriggerRule("欠着", 86, "general", "tier1"),
    TriggerRule("欠了", 58, "general", "tier1"),        # 仅在共现其他触发词/强正向词时过线
    TriggerRule("欠的", 58, "general", "tier1"),
    TriggerRule("小本本", 92, "general", "tier1"),
    TriggerRule("立flag", 95, "general", "tier1"),
    TriggerRule("立个flag", 95, "general", "tier1"),
    TriggerRule("画饼", 88, "general", "tier1"),
    TriggerRule("先记着", 88, "general", "tier1"),
    TriggerRule("先记上", 84, "general", "tier1"),
    TriggerRule("记一下", 78, "general", "tier1"),
    TriggerRule("记下来", 75, "general", "tier1"),
    TriggerRule("记得提醒我", 86, "general", "tier1"),
    TriggerRule("提醒我", 62, "general", "tier1"),      # 仅在共现正向词/其他触发词时过线
    TriggerRule("答应你们", 86, "general", "tier1"),
    TriggerRule("答应过", 60, "general", "tier1"),
    TriggerRule("说好了", 56, "general", "tier1"),
    TriggerRule("说好的", 56, "general", "tier1"),      # 需共现其他触发词或2+强正向词才过线
    TriggerRule("还债", 90, "general", "tier1"),        # 既可能提及旧账，也可能正在还债！

    # Tier 2：歌曲演唱 / 舞蹈翻跳 / 乐器才艺 / 双人合作承诺词
    TriggerRule("下次唱", 92, "song", "tier2"),
    TriggerRule("下次跳", 92, "dance", "tier2"),
    TriggerRule("一定会唱", 90, "song", "tier2"),
    TriggerRule("一定要唱", 88, "song", "tier2"),
    TriggerRule("一定会跳", 90, "dance", "tier2"),
    TriggerRule("一定要跳", 88, "dance", "tier2"),
    TriggerRule("下次表演", 84, "general", "tier2"),
    TriggerRule("唱给你们听", 86, "song", "tier2"),
    TriggerRule("吹给你们听", 86, "stream_plan", "tier2"),
    TriggerRule("弹给你们听", 86, "song", "tier2"),
    TriggerRule("跳给你们看", 88, "dance", "tier2"),
    TriggerRule("给大家唱", 58, "song", "tier2"),       # 需共现承诺/未来词才过线，避免即兴点歌刷屏
    TriggerRule("给你们唱", 60, "song", "tier2"),
    TriggerRule("给你们跳", 60, "dance", "tier2"),
    TriggerRule("学这首", 84, "song", "tier2"),
    TriggerRule("翻跳", 82, "dance", "tier2"),
    TriggerRule("扒舞", 82, "dance", "tier2"),
    TriggerRule("出翻唱", 90, "song", "tier2"),
    TriggerRule("出翻跳", 90, "dance", "tier2"),
    TriggerRule("双人翻跳", 82, "dance", "tier2"),
    TriggerRule("双人翻唱", 82, "song", "tier2"),
    TriggerRule("双人合唱", 78, "song", "tier2"),
    TriggerRule("双人舞", 58, "dance", "tier2"),        # 仅共现承诺词/欠账词时过线
    TriggerRule("双人曲", 60, "song", "tier2"),
    TriggerRule("再唱", 58, "song", "tier2"),           # 需共现2+正向词（如下次+和声+学）才过线
    TriggerRule("翻唱", 70, "song", "tier2"),
    TriggerRule("能不能录", 76, "song", "tier2"),
    TriggerRule("提前录", 72, "song", "tier2"),
    TriggerRule("写首歌", 82, "song", "tier2"),
    TriggerRule("练会了", 76, "general", "tier2"),
    TriggerRule("大功告成", 72, "general", "tier2"),

    # Tier 3：企划联动 / 主题回 / 照片视频 / 其它约定承诺词
    TriggerRule("下次玩", 85, "other", "tier3"),
    TriggerRule("下次播", 82, "stream_plan", "tier3"),
    TriggerRule("安排上", 80, "general", "tier3"),
    TriggerRule("一定玩", 84, "other", "tier3"),
    TriggerRule("一定播", 82, "stream_plan", "tier3"),
    TriggerRule("钢琴回", 78, "stream_plan", "tier3"),
    TriggerRule("笛子回", 78, "stream_plan", "tier3"),
    TriggerRule("弹唱回", 78, "stream_plan", "tier3"),
    TriggerRule("火锅回", 78, "stream_plan", "tier3"),
    TriggerRule("小作文回", 76, "stream_plan", "tier3"),
    TriggerRule("经典直播", 66, "stream_plan", "tier3"),
    TriggerRule("给你们做", 72, "other", "tier3"),
    TriggerRule("语音包", 76, "other", "tier3"),
    TriggerRule("发福利", 78, "other", "tier3"),
    TriggerRule("还没拍", 78, "other", "tier3"),
    TriggerRule("没有拍", 58, "other", "tier3"),
    TriggerRule("拍给", 58, "other", "tier3"),
    TriggerRule("录个", 72, "other", "tier3"),
    TriggerRule("拍个", 68, "other", "tier3"),
    TriggerRule("联动", 58, "stream_plan", "tier3"),
    TriggerRule("惩罚", 60, "other", "tier3"),

    # Tier 4：较宽泛的练习/想学信号（单靠它们分数较低，但若与其他词同窗共现会大幅提权）
    TriggerRule("想学", 52, "general", "tier4"),
    TriggerRule("学一下", 50, "general", "tier4"),
    TriggerRule("练舞", 55, "dance", "tier4"),
)

# 强正向词（在同一窗口出现时提权）
BOOST_WORDS = (
    "下次", "以后", "之后", "找时间", "改天", "等我", "将来",
    "一定", "答应", "保证", "说好", "正式", "可以哦", "收到",
    "给你", "给你们", "安排", "记账", "还债", "还没", "没有拍", "提醒",
    "双人", "和声", "版本", "练习", "教学", "学", "练", "录", "出",
)


def fetch_subtitle_context(
    corpus_db_path: Path,
    bvid: str,
    page: int,
    center_sec: float,
    before_sec: float = 45.0,
    after_sec: float = 25.0,
) -> List[Dict[str, Any]]:
    """只读读取指定分 P 某时间点前后的字幕上下文."""
    conn = open_corpus_readonly(corpus_db_path)
    try:
        rows = conn.execute(
            """
            SELECT start_sec, end_sec, speaker_name, content
            FROM subtitles
            WHERE bvid = ? AND page = ? AND is_visible = 1
              AND start_sec BETWEEN ? AND ?
            ORDER BY start_sec ASC
            """,
            (bvid, int(page), max(0.0, center_sec - before_sec), center_sec + after_sec),
        ).fetchall()
        return [
            {
                "t": round(float(r["start_sec"]), 1),
                "speaker": r["speaker_name"] or "",
                "text": r["content"] or "",
                "is_hit": abs(float(r["start_sec"]) - center_sec) <= 3.0,
            }
            for r in rows
        ]
    finally:
        conn.close()


def mine_candidates(
    corpus_db_path: Path,
    ledger_db: LedgerDB,
    *,
    since_date: Optional[str] = None,
    until_date: Optional[str] = None,
    target_videos: Optional[Sequence[Tuple[str, int]]] = None,
    members: Optional[Sequence[str]] = None,
    tiers: Sequence[str] = ("tier1", "tier2", "tier3"),
    cluster_gap_sec: float = 65.0,
    before_sec: float = 45.0,
    after_sec: float = 40.0,
    max_context_lines: int = 50,
    min_priority: int = 65,
    limit_episodes: int = 0,
) -> Dict[str, Any]:
    """扫描《枝江数据库》，召回并聚合欠账候选片段写入 ledger_db.candidates."""
    target_set: Optional[set[Tuple[str, int]]] = None
    if target_videos is not None:
        target_set = {(str(b).strip(), int(p or 1)) for b, p in target_videos if str(b).strip()}
        if not target_set:
            return {
                "total_clustered": 0,
                "inserted": 0,
                "skipped_existing": 0,
                "scanned_videos": 0,
                "keyword_counts": {},
                "tiers": list(tiers),
                "min_priority": min_priority,
            }

    conn = open_corpus_readonly(corpus_db_path)
    try:
        active_rules = [r for r in TRIGGER_RULES if r.tier in tiers]
        if not active_rules:
            active_rules = list(TRIGGER_RULES)

        # 1. 预加载可见视频元数据（仅几千行，瞬间入内存）
        v_rows = conn.execute(
            "SELECT bvid, page, title, part_title, pub_date, up_name, scene_type FROM videos WHERE is_visible = 1"
        ).fetchall()
        video_meta: Dict[Tuple[str, int], Dict[str, str]] = {}
        for vr in v_rows:
            title = vr["title"] or ""
            if vr["part_title"] and vr["part_title"] not in title:
                title = f"{title} - {vr['part_title']}"
            video_meta[(vr["bvid"], int(vr["page"]))] = {
                "title": title,
                "pub_date": vr["pub_date"] or "",
                "up_name": vr["up_name"] or "",
                "scene_type": vr["scene_type"] or "unknown",
            }

        # 2. 按规则执行 FTS5 召回
        raw_hits_by_vp: Dict[Tuple[str, int], List[Dict[str, Any]]] = defaultdict(list)
        keyword_counts: Dict[str, int] = {}

        date_cond = ""
        date_params: List[Any] = []
        if since_date:
            date_cond += " AND s.pub_date >= ?"
            date_params.append(since_date)
        if until_date:
            date_cond += " AND s.pub_date <= ?"
            date_params.append(until_date)
        if target_set is not None:
            target_bvids = sorted({bv for bv, _ in target_set})
            if len(target_bvids) <= 200:
                placeholders = ",".join("?" for _ in target_bvids)
                date_cond += f" AND s.bvid IN ({placeholders})"
                date_params.extend(target_bvids)

        member_set = set(members) if members else None

        for rule in active_rules:
            fts_q = build_fts_phrase(rule.keyword)
            if not fts_q:
                continue
            rows = conn.execute(
                f"""
                SELECT s.id, s.bvid, s.page, s.pub_date, s.up_name,
                       s.start_sec, s.end_sec, s.speaker_name, s.content
                FROM subtitles_fts f
                JOIN subtitles s ON s.id = f.rowid
                WHERE subtitles_fts MATCH ? AND s.is_visible = 1 {date_cond}
                """,
                [fts_q, *date_params],
            ).fetchall()

            matched_for_rule = 0
            for r in rows:
                if target_set is not None and (r["bvid"], int(r["page"])) not in target_set:
                    continue
                spk = r["speaker_name"] or ""
                # 排除纯电影/动画/游戏原声
                if spk == "其他/原声":
                    continue
                if member_set:
                    if r["up_name"] not in member_set and not any(m in spk for m in member_set):
                        continue
                matched_for_rule += 1
                raw_hits_by_vp[(r["bvid"], int(r["page"]))].append(
                    {
                        "id": int(r["id"]),
                        "start_sec": float(r["start_sec"]),
                        "end_sec": float(r["end_sec"]),
                        "pub_date": r["pub_date"],
                        "up_name": r["up_name"],
                        "speaker": spk or r["up_name"],
                        "content": r["content"] or "",
                        "keyword": rule.keyword,
                        "weight": rule.weight,
                        "category_hint": rule.category_hint,
                    }
                )
            keyword_counts[rule.keyword] = matched_for_rule

        # 3. 同分 P 内按时间间隔聚类为候选片段 (Episode)
        clustered_episodes: List[Dict[str, Any]] = []
        for (bvid, page), hits in raw_hits_by_vp.items():
            hits.sort(key=lambda x: x["start_sec"])
            clusters: List[List[Dict[str, Any]]] = []
            for h in hits:
                if not clusters or (h["start_sec"] - clusters[-1][-1]["start_sec"]) > cluster_gap_sec:
                    clusters.append([h])
                else:
                    clusters[-1].append(h)

            vmeta = video_meta.get((bvid, page), {})
            for cl in clusters:
                keywords = list(dict.fromkeys(h["keyword"] for h in cl))
                cats = list(dict.fromkeys(h["category_hint"] for h in cl if h["category_hint"] != "general"))
                max_w = max(h["weight"] for h in cl)
                # 多关键词共现大幅提权
                score = max_w + min(30, (len(keywords) - 1) * 15)

                unique_lines = list(dict.fromkeys(h["content"] for h in cl))
                hit_text = " / ".join(unique_lines[:4])
                if max_w < 90:
                    boost_hits = sum(1 for bw in BOOST_WORDS if bw in hit_text)
                    if boost_hits >= 2:
                        score += 12
                    elif boost_hits == 1:
                        score += 6

                if score < min_priority:
                    continue

                first_hit = cl[0]["start_sec"]
                last_hit = cl[-1]["start_sec"]
                # 以 30 秒分桶作为幂等键，多次增量挖掘不会重复插入同一事件
                bucket = int(first_hit // 30) * 30
                episode_key = f"{bvid}:{page}:{bucket}"

                # 统计主发言人
                spk_freq: Dict[str, int] = defaultdict(int)
                for h in cl:
                    spk_freq[h["speaker"]] += 1
                primary_speaker = max(spk_freq.items(), key=lambda x: x[1])[0]

                clustered_episodes.append(
                    {
                        "episode_key": episode_key,
                        "bvid": bvid,
                        "page": page,
                        "pub_date": cl[0]["pub_date"] or vmeta.get("pub_date", ""),
                        "up_name": cl[0]["up_name"] or vmeta.get("up_name", ""),
                        "video_title": vmeta.get("title", ""),
                        "scene_type": vmeta.get("scene_type", "unknown"),
                        "hit_start_sec": round(first_hit, 2),
                        "window_start_sec": round(max(0.0, first_hit - before_sec), 2),
                        "window_end_sec": round(last_hit + after_sec, 2),
                        "primary_speaker": primary_speaker,
                        "trigger_keywords": keywords,
                        "category_hints": cats or ["general"],
                        "priority_score": int(score),
                        "hit_text": hit_text,
                        "hit_ids": {h["id"] for h in cl},
                    }
                )

        # 按优先级 + 日期降序排列
        clustered_episodes.sort(key=lambda x: (-x["priority_score"], x["pub_date"]), reverse=False)
        clustered_episodes.sort(key=lambda x: (x["priority_score"], x["pub_date"]), reverse=True)
        if limit_episodes and limit_episodes > 0:
            clustered_episodes = clustered_episodes[:limit_episodes]

        # 4. 为每个候选片段抓取完整前后字幕上下文（走 idx_subtitles_bvid_page_start 索引，极快）
        for ep in clustered_episodes:
            hit_ids = ep.pop("hit_ids")
            ctx_rows = conn.execute(
                """
                SELECT id, start_sec, speaker_name, content
                FROM subtitles
                WHERE bvid = ? AND page = ? AND is_visible = 1
                  AND start_sec BETWEEN ? AND ?
                ORDER BY start_sec ASC
                """,
                (ep["bvid"], ep["page"], ep["window_start_sec"], ep["window_end_sec"]),
            ).fetchall()

            ctx_list = [
                {
                    "t": round(float(r["start_sec"]), 1),
                    "speaker": r["speaker_name"] or ep["up_name"],
                    "text": r["content"] or "",
                    "is_hit": int(r["id"]) in hit_ids,
                }
                for r in ctx_rows
            ]
            # 若窗口过长，围绕命中区间中点裁剪到 max_context_lines 条，避免截断后半段承诺
            if len(ctx_list) > max_context_lines:
                hit_indices = [i for i, c in enumerate(ctx_list) if c["is_hit"]]
                center = (
                    (hit_indices[0] + hit_indices[-1]) // 2
                    if hit_indices
                    else len(ctx_list) // 2
                )
                half = max_context_lines // 2
                start_i = max(0, center - half)
                end_i = min(len(ctx_list), start_i + max_context_lines)
                start_i = max(0, end_i - max_context_lines)
                ctx_list = ctx_list[start_i:end_i]
            ep["context"] = ctx_list

        inserted, skipped = ledger_db.upsert_candidates(clustered_episodes)

        scanned_videos_count = 0
        scanned_video_list: List[Dict[str, Any]] = []
        if not member_set and not limit_episodes:
            if target_set is not None:
                scanned_records = [
                    (bv, pg, video_meta[(bv, pg)]["pub_date"])
                    for (bv, pg) in target_set
                    if (bv, pg) in video_meta
                ]
            else:
                scanned_records = [
                    (bv, pg, meta["pub_date"])
                    for (bv, pg), meta in video_meta.items()
                    if (not since_date or meta["pub_date"] >= since_date)
                    and (not until_date or meta["pub_date"] <= until_date)
                ]
            scanned_records.sort(key=lambda x: (x[2], x[0], x[1]), reverse=True)
            scanned_video_list = [
                {
                    "bvid": bv,
                    "page": pg,
                    "pub_date": pub_dt,
                    "up_name": video_meta[(bv, pg)]["up_name"],
                    "title": video_meta[(bv, pg)]["title"],
                }
                for bv, pg, pub_dt in scanned_records[:50]
                if (bv, pg) in video_meta
            ]
            scanned_videos_count = ledger_db.record_scanned_videos(scanned_records)

        return {
            "total_clustered": len(clustered_episodes),
            "inserted": inserted,
            "skipped_existing": skipped,
            "scanned_videos": scanned_videos_count,
            "scanned_video_list": scanned_video_list,
            "keyword_counts": keyword_counts,
            "tiers": list(tiers),
            "min_priority": min_priority,
        }
    finally:
        conn.close()
