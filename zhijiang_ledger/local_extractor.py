"""零 AI 纯代码本地提取器：无需 Gemini / 任何大模型，直接将高优候选片段结构化入库.

设计原则（宁缺毋滥，长期可离线独立维护）：
1. 强立账信号门槛 + 否定/玩笑/当场即兴拦截（过滤“别记账/开玩笑/现在唱两句”等噪音）；
2. 三级确定性事项提取（零幻觉）：
   - A. 上下文明确出现的书名号/引号作品名（《...》 / 「...」）；
   - B. 动态曲库/事项词典命中（自动从 ledger.db 已有活跃账目学习歌名/舞名/企划名，越维护越准）；
   - C. 明确主题直播企划模式（如 钢琴回 / 火锅回 / 笛子回 / 弹唱回 / 观影回 / 画画回 / 粤语歌回 等）；
3. 若三级提取均未命中具体事项名称，直接标记候选为 skipped，绝不制造“待补名称”或泛词垃圾塞爆待审队列；
4. 提取出的明确条目通过 LedgerDB.create_or_merge_item 自动去重归并（老账自动续加 remind 时间线，新账交由 auto_reviewer 审校公开）。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .db import LedgerDB, canonicalize_members, normalize_title

# 必须至少命中其一才允许进入本地规则提取
_STRONG_PROMISE_CUES: Tuple[str, ...] = (
    "记账", "以记账", "欠账", "欠下来", "欠下", "欠着",
    "小本本", "立flag", "立个flag", "画饼", "先记着", "先记上", "记一下", "记下来",
    "答应你们", "下次唱", "下次跳", "下次播", "下次玩",
    "一定会唱", "一定会跳", "唱给你们听", "跳给你们看", "吹给你们听", "弹给你们听",
    "安排上", "出翻唱", "出翻跳", "双人翻跳", "双人翻唱", "双人合唱", "还没拍",
    "钢琴回", "笛子回", "弹唱回", "火锅回", "小作文回",
)

_FIRM_CUES: Tuple[str, ...] = (
    "记账", "以记账", "欠账", "欠下来", "欠下", "欠着",
    "小本本", "立flag", "立个flag", "答应你们", "一定会唱", "一定会跳",
    "下次唱", "下次跳", "下次播", "下次玩", "出翻唱", "出翻跳",
)

# 命中任意拒绝对话/玩笑/当场即兴词，直接跳过
_REFUSAL_OR_JOKE_CUES: Tuple[str, ...] = (
    "不准记账", "别记账", "不要记账", "拒绝记账", "没画饼", "不画饼",
    "开玩笑", "才怪", "骗你的", "逗你", "不可能",
    "现在给你唱", "现在唱两句", "这就唱", "加班再唱", "半个小时",
    "不想唱", "不会唱", "唱不了", "跳不了",
)

_QUOTE_TITLE_RE = re.compile(r"[《「『]([^《》「」『』\n]{2,20})[》」』]")
_BAD_TITLE_RE = re.compile(
    r"【|】|直播回放|直播录像|首播|小剧场|bilibili|DAY\d+|A-SOUL|枝江|欠债|欠账|还债|歌债|惩罚局|小本本|待补",
    re.I,
)

# 明确可独立追踪的直播企划词（按长度降序匹配）
_STREAM_PLAN_PATTERNS: Tuple[str, ...] = (
    "吉他弹唱回", "笛子弹唱回", "微醺电台回", "恐怖游戏回", "国风主题歌回",
    "R&B歌回", "粤语歌回", "国风歌回", "早安电台", "小作文回",
    "钢琴回", "笛子回", "弹唱回", "火锅回", "观影回", "画画回", "微醺回", "复刻回",
)

_DANCE_HINTS = ("跳", "舞", "翻跳", "扒舞", "编舞", "练舞", "双人舞", "宅舞", "男团舞")
_SONG_HINTS = ("唱", "歌", "翻唱", "和声", "弹唱", "清唱", "合唱", "录音室")
_PLAN_HINTS = ("观影", "电台", "直播", "专场", "联动", "双播", "歌回")
_OTHER_HINTS = ("玩", "游戏", "拍", "照片", "动态", "做饭", "电影", "番剧")

_DICT_SKIP_WORDS = {
    "唱歌", "跳舞", "直播", "歌回", "舞回", "杂谈", "聊天", "游戏",
    "翻唱", "翻跳", "弹唱", "整活", "记账", "画饼", "惩罚", "复刻",
    "双人舞", "双人曲", "欠歌", "欠舞", "KTV", "ktv", "电台",
}


def _build_known_works_dict(ledger_db: LedgerDB) -> List[Tuple[str, str, str]]:
    """从现有活跃账目动态构建 (匹配词, 规范标题, 品类) 词典，按匹配词长度降序排列."""
    items, _ = ledger_db.query_items(
        public_only=False,
        statuses=["owed", "in_progress", "fulfilled", "partial", "cancelled"],
        limit=5000,
    )
    seen: Dict[str, Tuple[str, str]] = {}
    bracket_re = re.compile(r"[（(【\[][^）)】\]]*[）)】\]]")
    for it in items:
        wt = (it.get("work_title") or "").strip()
        cat = it.get("category") or "other"
        if not wt or _BAD_TITLE_RE.search(wt):
            continue
        candidates_terms = [wt]
        core = bracket_re.sub("", wt).replace("《", "").replace("》", "").strip()
        if core and core != wt:
            candidates_terms.append(core)
        for alias in it.get("work_aliases") or []:
            a = str(alias).strip()
            if a:
                candidates_terms.append(a)
        for term in candidates_terms:
            clean = term.replace("《", "").replace("》", "").strip()
            if len(clean) < 2 or len(clean) > 20:
                continue
            if clean in _DICT_SKIP_WORDS or _BAD_TITLE_RE.search(clean):
                continue
            # 避免单英文短词误撞（如 "it", "go"）
            if clean.isascii() and len(clean) < 4:
                continue
            key = clean.lower()
            if key not in seen:
                seen[key] = (wt, cat)
    # 返回 (raw_lower_or_term, canon_title, category)，按长度降序优先长词
    entries = [(k, v[0], v[1]) for k, v in seen.items()]
    entries.sort(key=lambda x: len(x[0]), reverse=True)
    return entries


def _infer_category(text: str, category_hints: Sequence[str], default: str = "other") -> str:
    if any(h in text for h in _DANCE_HINTS):
        return "dance"
    if any(h in text for h in _SONG_HINTS):
        return "song"
    if any(h in text for h in _PLAN_HINTS):
        return "stream_plan"
    if any(h in text for h in _OTHER_HINTS):
        return "other"
    for ch in category_hints:
        if ch in ("song", "dance", "stream_plan", "other"):
            return ch
    return default


def _extract_one_candidate(
    cand: Dict[str, Any],
    known_works: Sequence[Tuple[str, str, str]],
) -> Optional[Dict[str, Any]]:
    """对单条候选执行纯代码确定性提取；若不满足高精度条件则返回 None."""
    ctx: List[Dict[str, Any]] = cand.get("context") or []
    hit_sec = float(cand.get("hit_start_sec") or 0.0)
    trigger_kws: List[str] = cand.get("trigger_keywords") or []
    cat_hints: List[str] = cand.get("category_hints") or []

    # 定位触发句及紧邻上下文
    near_lines = [c for c in ctx if abs(float(c.get("t", 0.0)) - hit_sec) <= 15.0]
    after_lines = [c for c in ctx if -2.0 <= (float(c.get("t", 0.0)) - hit_sec) <= 12.0]
    search_lines = [c for c in ctx if -35.0 <= (float(c.get("t", 0.0)) - hit_sec) <= 18.0]

    near_text = " ".join(c.get("text", "") for c in near_lines) or (cand.get("hit_text") or "")
    after_text = " ".join(c.get("text", "") for c in after_lines) or near_text
    search_text = " ".join(c.get("text", "") for c in search_lines) or near_text
    search_lower = search_text.lower()

    # 1. 拒绝对话 / 玩笑 / 当场即兴直接拦截
    if any(rk in after_text for rk in _REFUSAL_OR_JOKE_CUES):
        return None

    # 2. 强立账信号门槛（触发词或近窗文本必须有明确立账/承诺信号）
    has_strong = any(kw in _STRONG_PROMISE_CUES for kw in trigger_kws) or any(
        cue in near_text for cue in _STRONG_PROMISE_CUES
    )
    if not has_strong:
        return None

    # 3. 债务人归属（优先触发句发言人，兜底直播间）
    raw_speaker = (cand.get("primary_speaker") or "").strip()
    if not raw_speaker or raw_speaker == "其他/原声":
        raw_speaker = (cand.get("up_name") or "").strip()
    members, members_key = canonicalize_members(raw_speaker)
    if members_key in ("", "待确认"):
        members, members_key = canonicalize_members(cand.get("up_name") or "")
    if members_key in ("", "待确认"):
        return None

    # 4. 三级确定性标题提取
    work_title = ""
    category = ""
    match_mode = ""

    # Strategy A: 明确书名号 / 引号作品名
    for m in _QUOTE_TITLE_RE.finditer(search_text):
        t = m.group(1).strip()
        if len(t) >= 2 and not _BAD_TITLE_RE.search(t):
            work_title = t
            category = _infer_category(search_text, cat_hints, default="song")
            match_mode = "quoted_title"
            break

    # Strategy B: 动态已知曲库/事项词典命中
    if not work_title:
        for kw_lower, canon_title, canon_cat in known_works:
            if kw_lower in search_lower:
                work_title = canon_title
                category = canon_cat
                match_mode = "known_dict"
                break

    # Strategy C: 明确主题直播企划词
    if not work_title:
        for plan in _STREAM_PLAN_PATTERNS:
            if plan in search_text:
                work_title = plan
                category = "stream_plan"
                match_mode = "stream_plan"
                break

    if not work_title or _BAD_TITLE_RE.search(work_title):
        return None

    is_firm = any(fc in near_text for fc in _FIRM_CUES) or any(kw in _FIRM_CUES for kw in trigger_kws)
    quote = (cand.get("hit_text") or near_text).strip()[:160]
    vtitle = (cand.get("video_title") or "").strip()
    summary = f"（本地规则提取）{cand.get('pub_date', '')}《{vtitle or cand.get('up_name', '')}》中提及「{work_title}」：{quote[:80]}"

    return {
        "candidate_id": int(cand["id"]),
        "members": members,
        "category": category or "other",
        "work_title": work_title,
        "promise_strength": "firm" if is_firm else "casual",
        "mention_type": "remind" if match_mode == "known_dict" else "origin",
        "quote": quote,
        "summary": summary,
        "tags": ["本地规则提取", match_mode],
        "confidence": 0.88 if is_firm else 0.80,
    }


def extract_candidates_locally(
    ledger_db: LedgerDB,
    *,
    min_priority: int = 75,
    min_candidate_id: Optional[int] = None,
    limit: int = 500,
    auto_publish: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """零 AI 批量处理 pending 候选片段：提取明确账目入库，无法明确识别的标记 skipped."""
    known_works = _build_known_works_dict(ledger_db)
    cands, total_pending = ledger_db.list_candidates(
        status="pending",
        min_priority=min_priority,
        limit=limit,
        offset=0,
    )
    if min_candidate_id is not None:
        cands = [c for c in cands if int(c["id"]) >= int(min_candidate_id)]

    extracted_count = 0
    created_items = 0
    merged_items = 0
    skipped_count = 0
    samples: List[Dict[str, Any]] = []
    skipped_samples: List[Dict[str, Any]] = []

    for c in cands:
        cid = int(c["id"])
        res = _extract_one_candidate(c, known_works)
        if res is None:
            skipped_count += 1
            if len(skipped_samples) < 30:
                skipped_samples.append(
                    {
                        "candidate_id": cid,
                        "pub_date": c.get("pub_date", ""),
                        "up_name": c.get("primary_speaker") or c.get("up_name", ""),
                        "bvid": c.get("bvid", ""),
                        "page": int(c.get("page", 1) or 1),
                        "start_sec": float(c.get("hit_start_sec", 0.0) or 0.0),
                        "quote": c.get("hit_quote", ""),
                        "reason": "未命中明确作品/企划实体",
                    }
                )
            if not dry_run:
                ledger_db.mark_candidate_imported(cid, {"local_rule": "skipped_no_concrete_work"}, status="skipped")
            continue

        extracted_count += 1
        if len(samples) < 30:
            samples.append(
                {
                    "candidate_id": cid,
                    "members": res["members"],
                    "category": res["category"],
                    "work_title": res["work_title"],
                    "strength": res["promise_strength"],
                    "pub_date": c.get("pub_date", ""),
                    "bvid": c.get("bvid", ""),
                    "page": int(c.get("page", 1) or 1),
                    "start_sec": float(c.get("hit_start_sec", 0.0) or 0.0),
                    "quote": res["quote"],
                }
            )

        if dry_run:
            continue

        mention = {
            "candidate_id": cid,
            "mention_type": res["mention_type"],
            "bvid": c.get("bvid", ""),
            "page": int(c.get("page", 1) or 1),
            "start_sec": float(c.get("hit_start_sec", 0.0) or 0.0),
            "end_sec": float(c.get("window_end_sec", 0.0) or 0.0),
            "pub_date": c.get("pub_date", ""),
            "up_name": c.get("up_name", ""),
            "speaker_name": c.get("primary_speaker") or c.get("up_name", ""),
            "video_title": c.get("video_title", ""),
            "quote": res["quote"],
            "context_snapshot": c.get("context", []),
        }
        status = "owed" if auto_publish else "pending_review"
        _, was_merged = ledger_db.create_or_merge_item(
            members=res["members"],
            category=res["category"],
            work_title=res["work_title"],
            status=status,
            promise_strength=res["promise_strength"],
            summary=res["summary"],
            tags=res["tags"],
            source_type="local_rule",
            confidence=res["confidence"],
            mention=mention,
            auto_merge=True,
        )
        if was_merged:
            merged_items += 1
        else:
            created_items += 1
        ledger_db.mark_candidate_imported(cid, {"local_rule": res}, status="imported")

    return {
        "dry_run": dry_run,
        "scanned_pending": len(cands),
        "total_pending_available": total_pending,
        "known_dict_size": len(known_works),
        "extracted_count": extracted_count,
        "created_items": created_items,
        "merged_items": merged_items,
        "skipped_count": skipped_count,
        "samples": samples,
        "skipped_samples": skipped_samples,
    }
