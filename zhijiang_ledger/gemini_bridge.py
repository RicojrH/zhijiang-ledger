"""Gemini 网页版协作桥接层：导出即贴即用的批次提示词包 + 容错解析 Gemini 输出 JSON 入库."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import VALID_CATEGORIES, VALID_PROMISE_STRENGTHS
from .db import LedgerDB, canonicalize_members, normalize_title


GEMINI_SYSTEM_PROMPT = """你是一位熟悉虚拟偶像团体 A-SOUL（嘉然、贝拉、乃琳、向晚）及枝江成员（心宜、思诺）直播语境的「枝江记账本」专业编审。

我将给你一批从直播回放 AI 字幕中初筛出来的【候选片段】。每条片段带有 `candidate_id`、日期、直播间、视频标题，以及带时间戳与声纹发言人的前后字幕（`>>>` 标记为触发句）。

请你逐条仔细阅读上下文，判断该片段里是否出现了主播**答应/承诺要做但当下还没做完的“欠账 / 已记账 / 立 Flag”**，或者主播**正在履行过去欠账的“还债线索”**，并严格按下方 JSON 数组格式输出。

### 一、判定标准（非常重要）
1. **哪些算有效欠账（`is_valid_promise: true`, `record_kind: "promise"`）**：
   - 主播答应之后唱歌、翻唱、学歌、合唱、弹唱、写歌（`song`）
   - 主播答应之后翻跳、扒舞、练舞、出舞蹈室/团舞（`dance`）
   - 主播答应开某场主题歌回、电台回、观影回、联动、特别企划专场（`stream_plan`）
   - 其它任何具体承诺/约定，如玩某款游戏、发动态、做饭、整活挑战、福利等（`other`）
   - 注：哪怕是弹幕起哄、主播嘴上说“可以先记账 / 记小本本 / 下次安排 / 下次一定”，只要对应了一个**具体可追踪的事项**，就算有效欠账（可通过 `promise_strength` 区分郑重程度）。
2. **哪些算“还债线索”（`is_valid_promise: true`, `record_kind: "fulfillment_clue"`）**：
   - 主播明确表示“今天来还上次欠的《XXX》的债 / 交作业 / 兑现上次记账的翻跳”。
3. **哪些必须过滤为无效（`is_valid_promise: false`）**：
   - 单纯吐槽“不要记账 / 我没画饼 / 拒绝记账”且没有答应任何具体事项；
   - 夸别人/聊粉丝二创的翻跳、翻唱（不是主播自己要做）；
   - 仅仅空泛说“我画饼了 / 已记账”但结合完整上下文完全看不出具体答应做什么，且连模糊方向都没有；
   - ASR 识别错误或主播看串弹幕导致的误触发（例如“以记账”其实是在读错词）。
4. **挖掘技巧**：
   - **歌名 / 舞名 / 游戏名经常出现在 `>>>` 触发句之前 10~40 秒的上下文里**，请务必往前细看！
   - AI 字幕常有同音错字（如《Lonely Christmas》、歌名错字），请结合常识顺手修正为规范名称，原称可放入 `work_aliases`。
   - 如果主播明确答应要唱/跳/玩“这首歌/这个舞”，但字幕全程确实没说出具体名字，仍可保留（`is_valid_promise: true`），并在 `work_title` 填写 `待补名称（简要描述，如：粉丝点歌的粤语歌）`，方便人工点链接看画面补全。
   - **债务人（`members`）以实际答应要做的成员为准**（团播时看声纹和对话内容，不要直接盲信直播间名字；多人共同承诺可填数组如 `["嘉然", "贝拉"]`，全员填 `["全员"]`）。
   - 如果同一个 `candidate_id` 片段里连续记了 2 个不同的账，可以输出 2 条相同 `candidate_id` 的对象！

### 二、严格输出格式（只输出一个 ```json 代码块，不要附加多余解释）
请为输入中的**每一个 `candidate_id`** 至少输出一条 JSON 对象（无效片段也输出 `is_valid_promise: false` 以便系统标记已审，绝不遗漏）：

```json
[
  {
    "candidate_id": 101,
    "is_valid_promise": true,
    "record_kind": "promise",
    "members": ["乃琳"],
    "category": "song",
    "work_title": "Lonely Christmas",
    "work_aliases": ["粤语版Lonely Christmas"],
    "promise_strength": "casual",
    "mention_type": "origin",
    "quote": "同学我要Lonely Christmas，可以先记账",
    "summary": "聊到节目排期不够唱歌，粉丝点歌粤语版《Lonely Christmas》，乃琳答应先记账以后唱。",
    "tags": ["粤语版"],
    "confidence": 0.95
  },
  {
    "candidate_id": 102,
    "is_valid_promise": false,
    "reason": "只是在调侃弹幕别记账，未涉及具体承诺事项"
  }
]
```

字段枚举限制：
- `record_kind`: `"promise"` | `"fulfillment_clue"`
- `members`: 从 `["嘉然", "贝拉", "乃琳", "向晚", "心宜", "思诺", "全员"]` 中选择
- `category`: `"song"` | `"dance"` | `"stream_plan"` | `"other"`
- `promise_strength`: `"firm"`（郑重立Flag/明确答应）| `"casual"`（口头先记账/有空安排）| `"tease"`（弹幕起哄强行记账/画饼）
- `mention_type`: `"origin"`（首次记账）| `"remind"`（旧账被催/重提）| `"progress"`（透露正在练/筹备进度）

---
以下是本批次待分析的候选片段：
"""


def _fmt_sec(sec: float) -> str:
    s = max(0, int(sec))
    h, rem = divmod(s, 3600)
    m, sec_i = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{sec_i:02d}" if h > 0 else f"{m:02d}:{sec_i:02d}"


def format_candidates_for_gemini(
    candidates: Sequence[Dict[str, Any]],
    *,
    include_prompt: bool = True,
) -> str:
    """将一批候选上下文格式化为最适合 Gemini 网页版阅读的紧凑 Markdown 文本."""
    parts: List[str] = []
    if include_prompt:
        parts.append(GEMINI_SYSTEM_PROMPT.strip())
        parts.append("")

    for idx, c in enumerate(candidates, 1):
        kws = ", ".join(c.get("trigger_keywords", []))
        header = (
            f"### 片段 #{idx} | candidate_id: {c['id']} | 日期: {c['pub_date']} | "
            f"直播间: {c['up_name']} | 触发词: [{kws}]"
        )
        lines = [header]
        if c.get("video_title"):
            lines.append(f"视频标题: {c['video_title']} ({c['bvid']} P{c.get('page', 1)})")
        lines.append("字幕上下文:")
        for ctx in c.get("context", []):
            prefix = ">>> " if ctx.get("is_hit") else "    "
            spk = ctx.get("speaker") or c.get("up_name", "")
            t_str = _fmt_sec(float(ctx.get("t", 0.0)))
            lines.append(f"{prefix}[{t_str}] {spk}: {ctx.get('text', '')}")
        parts.append("\n".join(lines))

    return "\n\n---\n\n".join(parts) + "\n"


def export_gemini_batches(
    ledger_db: LedgerDB,
    exports_dir: Path,
    *,
    batch_size: int = 25,
    max_batches: int = 20,
    min_priority: int = 75,
    category_hint: Optional[str] = None,
    member: Optional[str] = None,
    only_pending: bool = True,
    after_id: Optional[int] = None,
) -> Dict[str, Any]:
    """从 candidates 表按优先级分批导出 Gemini 网页版即贴即用批次文件."""
    exports_dir.mkdir(parents=True, exist_ok=True)
    status_filter = "pending" if only_pending else "all"
    need_count = max(1, batch_size * max_batches)
    cands, total_avail = ledger_db.list_candidates(
        status=status_filter,
        min_priority=min_priority,
        category_hint=category_hint,
        member=member,
        after_id=after_id,
        limit=need_count,
        offset=0,
    )

    if not cands:
        return {
            "exported_batches": [],
            "exported_candidates": 0,
            "remaining_available": 0,
        }

    # 查找已有最大批次编号，避免覆盖旧文件
    existing_nums = []
    for p in exports_dir.glob("batch_*.md"):
        m = re.match(r"batch_(\d+)", p.stem)
        if m:
            existing_nums.append(int(m.group(1)))
    next_num = (max(existing_nums) + 1) if existing_nums else 1

    exported_files: List[Dict[str, Any]] = []
    total_exported = 0
    for i in range(0, len(cands), batch_size):
        chunk = cands[i : i + batch_size]
        bnum = next_num + (i // batch_size)
        min_p = min(c["priority_score"] for c in chunk)
        max_p = max(c["priority_score"] for c in chunk)
        tag = member or category_hint or "all"
        batch_name = f"batch_{bnum:03d}_{tag}_p{max_p}-{min_p}.md"
        out_path = exports_dir / batch_name
        content = format_candidates_for_gemini(chunk, include_prompt=True)
        out_path.write_text(content, encoding="utf-8")

        cand_ids = [int(c["id"]) for c in chunk]
        ledger_db.mark_candidates_exported(cand_ids, batch_name)
        total_exported += len(chunk)
        exported_files.append(
            {
                "batch_name": batch_name,
                "path": str(out_path),
                "count": len(chunk),
                "priority_range": [min_p, max_p],
                "date_range": [min(c["pub_date"] for c in chunk), max(c["pub_date"] for c in chunk)],
            }
        )

    # 顺手生成/刷新独立提示词说明文件
    guide_path = exports_dir / "00_提示词模板.md"
    guide_path.write_text(GEMINI_SYSTEM_PROMPT.strip() + "\n", encoding="utf-8")

    return {
        "exported_batches": exported_files,
        "exported_candidates": total_exported,
        "remaining_available": max(0, total_avail - total_exported),
        "exports_dir": str(exports_dir),
    }


def extract_json_records(raw_text: str) -> List[Dict[str, Any]]:
    """容错解析 Gemini 网页版复制回来的整段文本（支持 ```json 代码块、多段数组、多余解释文字与尾逗号）."""
    text = (raw_text or "").strip()
    if not text:
        return []

    blocks: List[str] = []
    for m in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE):
        blocks.append(m.group(1).strip())
    if not blocks:
        # 尝试直接找最外层 [...]
        first_lb = text.find("[")
        last_rb = text.rfind("]")
        if first_lb != -1 and last_rb > first_lb:
            blocks.append(text[first_lb : last_rb + 1])
        else:
            blocks.append(text)

    records: List[Dict[str, Any]] = []
    for blk in blocks:
        cleaned = blk.strip()
        # 容错：去掉对象/数组尾随逗号
        cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON 解析失败，请检查是否完整复制了 Gemini 的代码块: {exc}") from exc

        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict):
                    records.append(item)
        elif isinstance(parsed, dict):
            if isinstance(parsed.get("items"), list):
                for item in parsed["items"]:
                    if isinstance(item, dict):
                        records.append(item)
            else:
                records.append(parsed)
    return records


def import_gemini_response(
    ledger_db: LedgerDB,
    raw_text: str,
    *,
    source_name: str = "web_paste",
    auto_publish: bool = False,
) -> Dict[str, Any]:
    """将 Gemini 网页版输出的 JSON 解析并导入记账本（自动归并同人同作品、挂接还债线索、标记候选状态）."""
    records = extract_json_records(raw_text)
    if not records:
        raise ValueError("未在输入文本中识别到有效的 JSON 记录数组。")

    created_items = 0
    merged_items = 0
    fulfillment_clues = 0
    rejected_count = 0
    valid_promises = 0
    errors: List[str] = []
    touched_item_ids: List[int] = []

    default_status = "owed" if auto_publish else "pending_review"

    for idx, rec in enumerate(records, 1):
        cand_id = rec.get("candidate_id")
        cand: Optional[Dict[str, Any]] = None
        if cand_id is not None:
            try:
                cand = ledger_db.get_candidate(int(cand_id))
            except Exception:
                cand = None

        is_valid = bool(rec.get("is_valid_promise", False))
        if not is_valid:
            rejected_count += 1
            if cand:
                ledger_db.mark_candidate_imported(int(cand["id"]), rec, status="imported")
            continue

        record_kind = str(rec.get("record_kind", "promise")).strip().lower()
        work_title = str(rec.get("work_title", "")).strip()
        if not work_title:
            errors.append(f"第 {idx} 条（candidate_id={cand_id}）缺少 work_title，已跳过")
            continue

        raw_members = rec.get("members") or (cand["primary_speaker"] if cand else "")
        canon_members, members_key = canonicalize_members(raw_members)
        category = str(rec.get("category", "other")).strip().lower()
        if category not in VALID_CATEGORIES:
            category = "other"

        strength = str(rec.get("promise_strength", "casual")).strip().lower()
        if strength not in VALID_PROMISE_STRENGTHS:
            strength = "casual"

        mention_type = str(rec.get("mention_type", "origin")).strip().lower()
        quote = str(rec.get("quote", "")).strip() or (cand["hit_text"] if cand else "")
        summary = str(rec.get("summary", "")).strip()
        tags = rec.get("tags") if isinstance(rec.get("tags"), list) else []
        aliases = rec.get("work_aliases") if isinstance(rec.get("work_aliases"), list) else []
        try:
            confidence = float(rec.get("confidence", 0.85))
        except Exception:
            confidence = 0.85

        # 若 Gemini 识别出这是“还债线索”，尝试匹配已有欠账并挂为未确认成果
        if record_kind == "fulfillment_clue" and cand:
            norm = normalize_title(work_title)
            matched_id = _find_matching_item_id(ledger_db, members_key, norm)
            if matched_id is not None:
                ledger_db.add_fulfillment(
                    matched_id,
                    {
                        "fulfill_type": "live_replay",
                        "bvid": cand["bvid"],
                        "page": cand["page"],
                        "start_sec": cand["hit_start_sec"],
                        "title": cand.get("video_title") or f"{cand['pub_date']} 直播还债线索",
                        "pub_date": cand["pub_date"],
                        "note": summary or quote,
                        "match_source": "gemini",
                        "match_score": confidence,
                        "verified": False,
                    },
                    mark_fulfilled_if_verified=False,
                )
                fulfillment_clues += 1
                ledger_db.mark_candidate_imported(int(cand["id"]), rec, status="imported")
                continue

        mention_payload: Optional[Dict[str, Any]] = None
        if cand:
            mention_payload = {
                "candidate_id": int(cand["id"]),
                "mention_type": mention_type,
                "bvid": cand["bvid"],
                "page": cand["page"],
                "start_sec": cand["hit_start_sec"],
                "end_sec": cand["window_end_sec"],
                "pub_date": cand["pub_date"],
                "up_name": cand["up_name"],
                "speaker_name": cand["primary_speaker"],
                "video_title": cand.get("video_title", ""),
                "quote": quote,
                "context_snapshot": cand.get("context", []),
            }
        elif rec.get("bvid") or rec.get("pub_date"):
            mention_payload = {
                "mention_type": mention_type,
                "bvid": str(rec.get("bvid", "")),
                "page": int(rec.get("page", 1) or 1),
                "start_sec": float(rec.get("start_sec", 0.0) or 0.0),
                "pub_date": str(rec.get("pub_date", "")),
                "up_name": str(rec.get("up_name", canon_members[0] if canon_members else "")),
                "speaker_name": "+".join(canon_members),
                "video_title": str(rec.get("video_title", "")),
                "quote": quote,
                "context_snapshot": [],
            }

        item_id, was_merged = ledger_db.create_or_merge_item(
            members=canon_members,
            category=category,
            work_title=work_title,
            status=default_status,
            promise_strength=strength,
            summary=summary,
            tags=tags,
            aliases=aliases,
            source_type="gemini",
            confidence=confidence,
            mention=mention_payload,
            auto_merge=True,
        )
        valid_promises += 1
        touched_item_ids.append(item_id)
        if was_merged:
            merged_items += 1
        else:
            created_items += 1

        if cand:
            ledger_db.mark_candidate_imported(int(cand["id"]), rec, status="imported")

    ledger_db.log_import_run(
        source_name=source_name,
        total_records=len(records),
        valid_promises=valid_promises,
        created_items=created_items,
        merged_items=merged_items,
        rejected_count=rejected_count,
    )

    return {
        "source_name": source_name,
        "total_records": len(records),
        "valid_promises": valid_promises,
        "created_items": created_items,
        "merged_items": merged_items,
        "fulfillment_clues": fulfillment_clues,
        "rejected_count": rejected_count,
        "errors": errors,
        "touched_item_ids": list(dict.fromkeys(touched_item_ids)),
    }


def _find_matching_item_id(ledger_db: LedgerDB, members_key: str, norm_title: str) -> Optional[int]:
    if not norm_title:
        return None
    with ledger_db.connect() as conn:
        row = conn.execute(
            """
            SELECT id FROM ledger_items
            WHERE norm_title = ? AND status != 'rejected'
            ORDER BY CASE WHEN members_key = ? THEN 0 ELSE 1 END, id ASC
            LIMIT 1
            """,
            (norm_title, members_key),
        ).fetchone()
    return int(row["id"]) if row else None


GEMINI_REVIEW_PROMPT = """你是一位熟悉虚拟偶像团体 A-SOUL（嘉然、贝拉、乃琳、向晚）及枝江成员（心宜、思诺）直播语境的「枝江记账本」终审主编。

我将给你：
1. 【库内已有公开账目索引】（用于检查是否与现有账目语义重复、需要合并）；
2. 【本批待复审账目】（每条含 `item_id`、成员、品类、当前状态、标题、记账原因、原话以及前后字幕上下文）。

请你逐条复核，严格过滤误报、纠正错别字标题、合并重复项，并输出 JSON 数组。

### 审核动作（`action`）四选一：
- `"approve"`：确认是有效欠账（或保持现有有效状态），准予公开。若原标题有错别字/不够规范，或 `summary` 不够清晰，可一并给出修正后的 `work_title`、`summary`、`category`、`members`。
- `"reject"`：确认为误报（如仅吐槽不记账、聊别人的作品、ASR 误听、完全找不到具体承诺事项），标为忽略不公开，并在 `reason` 写明原因。
- `"merge"`：发现该条目与【库内已有公开账目索引】或本批中另一条 `target_id` 实际上是**同一件事**（例如名字写法不同、简繁/别名差异、后续催账被单开了条目），将其合并进 `target_id`。
- `"keep"`：仅靠现有字幕上下文无法确定真假或歌名，保留待人工看原片核实，并在 `reason` 写明核实要点。

### 严格输出格式（只输出一个 ```json 代码块，不要附加多余解释）：
```json
[
  {
    "item_id": 201,
    "action": "approve",
    "work_title": "Lonely Christmas",
    "summary": "粉丝点歌粤语版《Lonely Christmas》，乃琳答应先记账。",
    "reason": "承诺明确，歌名已规范"
  },
  {
    "item_id": 202,
    "action": "merge",
    "target_id": 115,
    "reason": "与已有条目 #115《Lonely Christmas》为同一首点歌"
  },
  {
    "item_id": 203,
    "action": "reject",
    "reason": "主播明确拒绝记账且未答应任何具体曲目"
  },
  {
    "item_id": 204,
    "action": "keep",
    "reason": "字幕未说出具体歌名，需点原片确认画面"
  }
]
```
"""


def build_gemini_review_package(
    ledger_db: LedgerDB,
    *,
    scope: str = "pending_review",
    member: Optional[str] = None,
    limit: int = 40,
) -> Dict[str, Any]:
    """将待审/已公开账目打包为可直接粘贴给 Gemini 网页端的 AI 复审提示词包."""
    eff_scope = scope if scope in ("pending_review", "public", "all_active") else "pending_review"
    members_filter = [member.strip()] if member and member.strip() else None

    if eff_scope == "pending_review":
        items, total_matching = ledger_db.query_items(
            public_only=False,
            statuses=["pending_review"],
            members=members_filter,
            sort="newest",
            limit=limit,
            offset=0,
            include_context=True,
        )
    elif eff_scope == "public":
        items, total_matching = ledger_db.query_items(
            public_only=True,
            members=members_filter,
            sort="newest",
            limit=limit,
            offset=0,
            include_context=True,
        )
    else:
        items, total_matching = ledger_db.query_items(
            public_only=False,
            statuses=["pending_review", "owed", "in_progress", "fulfilled", "partial"],
            members=members_filter,
            sort="newest",
            limit=limit,
            offset=0,
            include_context=True,
        )

    if not items:
        return {
            "scope": eff_scope,
            "count": 0,
            "total_matching": 0,
            "text": "",
            "char_count": 0,
        }

    # 构建已有公开账目轻量索引，方便 Gemini 识别语义重复并输出 merge target_id
    existing_public, _ = ledger_db.query_items(
        public_only=True,
        members=members_filter,
        sort="newest",
        limit=400,
        offset=0,
        include_context=False,
    )
    review_ids = {int(it["id"]) for it in items}
    index_lines: List[str] = []
    for ex in existing_public:
        ex_id = int(ex["id"])
        if eff_scope != "pending_review" and ex_id in review_ids:
            # 允许同批互相合并，仍保留在索引中
            pass
        m_str = "+".join(ex.get("members") or [])
        index_lines.append(
            f"- #{ex_id} | {m_str} | {ex.get('category')} | {ex.get('work_title')} | {ex.get('first_promised_date') or '-'}"
        )

    parts: List[str] = [GEMINI_REVIEW_PROMPT.strip()]
    if index_lines:
        parts.append("## 库内已有公开账目索引（用于查重合并）\n" + "\n".join(index_lines))

    item_blocks: List[str] = ["## 本批待复审账目"]
    for idx, it in enumerate(items, 1):
        m_str = "+".join(it.get("members") or [])
        lines = [
            (
                f"### 账目 #{idx} | item_id: {it['id']} | 状态: {it['status']} | "
                f"成员: {m_str} | 品类: {it['category']} | 置信度: {it.get('confidence', 0):.2f} | "
                f"日期: {it.get('first_promised_date') or '-'}"
            ),
            f"当前标题: {it.get('work_title', '')}",
        ]
        if it.get("summary"):
            lines.append(f"记账原因: {it['summary']}")
        if it.get("note"):
            lines.append(f"当前备注: {it['note']}")
        for mi, m in enumerate((it.get("mentions") or [])[:2], 1):
            lines.append(
                f"原话{mi} ({m.get('pub_date', '')} {m.get('bvid', '')}): “{m.get('quote', '')}”"
            )
            ctx = m.get("context_snapshot") or []
            if ctx:
                lines.append("字幕上下文:")
                for c in ctx[:16]:
                    prefix = ">>> " if c.get("is_hit") else "    "
                    t_str = _fmt_sec(float(c.get("t", 0.0)))
                    lines.append(f"{prefix}[{t_str}] {c.get('speaker', '')}: {c.get('text', '')}")
        item_blocks.append("\n".join(lines))

    parts.append("\n\n---\n\n".join(item_blocks))
    full_text = "\n\n---\n\n".join(parts) + "\n"
    return {
        "scope": eff_scope,
        "count": len(items),
        "total_matching": total_matching,
        "text": full_text,
        "char_count": len(full_text),
    }


def apply_gemini_review(
    ledger_db: LedgerDB,
    raw_text: str,
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """解析 Gemini 网页端 AI 复审 JSON，批量执行通过、忽略、合并、留审与标题纠错."""
    records = extract_json_records(raw_text)
    if not records:
        raise ValueError("未在输入文本中识别到有效的 JSON 审核数组。")

    approved_count = 0
    rejected_count = 0
    merged_count = 0
    kept_count = 0
    errors: List[str] = []
    actions: List[Dict[str, Any]] = []

    for idx, rec in enumerate(records, 1):
        raw_id = rec.get("item_id")
        try:
            item_id = int(raw_id)
        except Exception:
            errors.append(f"第 {idx} 条缺少有效 item_id（{raw_id!r}），已跳过")
            continue

        item = ledger_db.get_item(item_id, include_unverified_fulfillments=True)
        if not item:
            errors.append(f"第 {idx} 条 item_id={item_id} 不存在，已跳过")
            continue

        action = str(rec.get("action", "")).strip().lower()
        if action not in ("approve", "reject", "merge", "keep"):
            errors.append(f"item_id={item_id} 无效 action={action!r}（仅支持 approve/reject/merge/keep）")
            continue

        reason = str(rec.get("reason", "")).strip()
        patch_fields: Dict[str, Any] = {}
        if rec.get("work_title") and str(rec.get("work_title")).strip():
            patch_fields["work_title"] = str(rec["work_title"]).strip()
        if rec.get("summary") and str(rec.get("summary")).strip():
            patch_fields["summary"] = str(rec["summary"]).strip()
        if rec.get("category") and str(rec.get("category")).strip().lower() in VALID_CATEGORIES:
            patch_fields["category"] = str(rec["category"]).strip().lower()
        if rec.get("members"):
            canon_m, _ = canonicalize_members(rec["members"])
            if canon_m:
                patch_fields["members"] = canon_m

        if action == "approve":
            if item["status"] in ("pending_review", "rejected"):
                patch_fields["status"] = "owed"
            patch_fields["is_public"] = True
            if not dry_run:
                ledger_db.update_item(item_id, patch_fields)
            approved_count += 1
            actions.append({"item_id": item_id, "action": "approve", "title": patch_fields.get("work_title", item["work_title"]), "reason": reason})

        elif action == "reject":
            patch_fields["status"] = "rejected"
            patch_fields["is_public"] = False
            if reason:
                old_note = (item.get("note") or "").strip()
                tag_note = f"[AI复审忽略] {reason}"
                patch_fields["note"] = f"{old_note}；{tag_note}".strip("；") if old_note and tag_note not in old_note else (old_note or tag_note)
            if not dry_run:
                ledger_db.update_item(item_id, patch_fields)
            rejected_count += 1
            actions.append({"item_id": item_id, "action": "reject", "title": item["work_title"], "reason": reason})

        elif action == "merge":
            raw_tid = rec.get("target_id")
            try:
                target_id = int(raw_tid)
            except Exception:
                errors.append(f"item_id={item_id} action=merge 但缺少有效 target_id（{raw_tid!r}）")
                continue
            if target_id == item_id:
                errors.append(f"item_id={item_id} target_id 不能指向自己")
                continue
            target_item = ledger_db.get_item(target_id, include_unverified_fulfillments=True)
            if not target_item:
                errors.append(f"item_id={item_id} 的合并目标 target_id={target_id} 不存在")
                continue
            if not dry_run:
                if patch_fields:
                    ledger_db.update_item(item_id, patch_fields)
                ledger_db.merge_items(target_id, item_id)
            merged_count += 1
            actions.append({"item_id": item_id, "action": "merge", "target_id": target_id, "title": item["work_title"], "target_title": target_item["work_title"], "reason": reason})

        elif action == "keep":
            if reason:
                old_note = (item.get("note") or "").strip()
                tag_note = f"[AI复审留审] {reason}"
                patch_fields["note"] = f"{old_note}；{tag_note}".strip("；") if old_note and tag_note not in old_note else (old_note or tag_note)
            if patch_fields and not dry_run:
                ledger_db.update_item(item_id, patch_fields)
            kept_count += 1
            actions.append({"item_id": item_id, "action": "keep", "title": item["work_title"], "reason": reason})

    return {
        "dry_run": dry_run,
        "total_records": len(records),
        "approved_count": approved_count,
        "rejected_count": rejected_count,
        "merged_count": merged_count,
        "kept_count": kept_count,
        "errors": errors,
        "actions": actions,
    }
