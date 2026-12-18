"""OpenAI 兼容大模型直连提取器（默认适配 DeepSeek，兼容通义千问/硅基流动/Kimi/智谱/Ollama）.

特性：
- 仅依赖已有 httpx，零新增第三方包；
- 紧凑上下文 + 仅输出有效欠账条目（省 80%+ token 费用），未命中的自动回填为已审过滤；
- 严格禁止视频标题误填、玩笑起哄与当场即兴；
- 与 import_gemini_response 复用同一套幂等入库与审计链路；
- 若未配置 LLM_API_KEY 或接口不可用，updater.py 会自动无缝降级回纯代码 local_extractor.py。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Sequence

import httpx

from .db import LedgerDB
from .gemini_bridge import extract_json_records, import_gemini_response

_LLM_SYSTEM_PROMPT = """你是「枝江记账本」专业编审，熟悉 A-SOUL（嘉然、贝拉、乃琳、向晚）及枝江成员（心宜、思诺）直播语境。
请从给出的直播字幕片段中，严格筛选出主播**明确答应/承诺之后要做但当下未完成的欠账（promise）**，或**明确在还过去欠账的线索（fulfillment_clue）**。

严格判定规则（宁缺毋滥）：
1. **只输出有效条目**！纯吐槽、拒绝记账（“别记账/不准记账”）、开玩笑、当场即兴（“现在唱两句/加班再唱”）、看不出具体事项的，直接忽略不要输出。
2. **绝对禁止**把原视频标题（如“【直播回放】…”、“首播来了”）或空泛词（如“欠歌/惩罚局/练习进展”）当作 `work_title`！
3. `work_title` 必须是具体可追踪的歌名、舞名、游戏名、主题回（如“钢琴回/火锅回”）或具体约定；歌名/舞名常在 `>` 触发句前几行，请顺手修正 AI 字幕同音错字。
4. `members` 从 `["嘉然","贝拉","乃琳","向晚","心宜","思诺","全员"]` 选择实际答应的成员（双人/多人填数组）。
5. `category` 仅限 `"song" | "dance" | "stream_plan" | "other"`；`promise_strength` 仅限 `"firm" | "casual" | "tease"`；`mention_type` 仅限 `"origin" | "remind" | "progress"`；`record_kind` 仅限 `"promise" | "fulfillment_clue"`。
6. 仅输出一个合法的 JSON 数组（不要任何前后解释；若本批全无效则输出 `[]`）：
[{"candidate_id":101,"record_kind":"promise","members":["乃琳"],"category":"song","work_title":"Lonely Christmas","work_aliases":["粤语版Lonely Christmas"],"promise_strength":"firm","mention_type":"origin","quote":"可以先记账","summary":"粉丝点歌粤语版《Lonely Christmas》，乃琳答应记账以后唱。","tags":["粤语版"],"confidence":0.95}]"""


def _fmt_sec(sec: float) -> str:
    s = max(0, int(sec))
    h, rem = divmod(s, 3600)
    m, sec_i = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{sec_i:02d}" if h > 0 else f"{m:02d}:{sec_i:02d}"


def _format_compact_candidate(cand: Dict[str, Any]) -> str:
    ctx: List[Dict[str, Any]] = cand.get("context") or []
    hit_indices = [i for i, c in enumerate(ctx) if c.get("is_hit")]
    if hit_indices:
        first_hit, last_hit = hit_indices[0], hit_indices[-1]
    else:
        first_hit = last_hit = len(ctx) // 2
    start = max(0, first_hit - 12)
    end = min(len(ctx), last_hit + 12)
    max_lines = 40
    if end - start > max_lines:
        # 优先保留全部命中区间及其后的答复，再向前回溯上下文
        end = min(len(ctx), max(last_hit + 8, start + max_lines))
        start = max(0, end - max_lines)
    kws = ",".join(cand.get("trigger_keywords") or [])
    vtitle = (cand.get("video_title") or "")[:36]
    up = cand.get("up_name") or ""
    lines = [f"#{cand['id']} | {cand.get('pub_date', '')} | {up} | {vtitle} | [{kws}]"]
    for c in ctx[start:end]:
        mark = ">" if c.get("is_hit") else " "
        spk = c.get("speaker") or up
        lines.append(f"{mark}[{_fmt_sec(float(c.get('t', 0.0)))}]{spk}:{c.get('text', '')}")
    return "\n".join(lines)


def call_openai_compatible_chat(
    *,
    api_key: str,
    base_url: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout: float = 90.0,
) -> str:
    """调用 OpenAI 兼容 Chat Completions 接口（DeepSeek / 通义千问 / 硅基流动等）."""
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload: Dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.1,
    }
    resp = httpx.post(url, headers=headers, json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise ValueError(f"LLM 接口未返回 choices: {str(data)[:200]}")
    msg = choices[0].get("message") or {}
    return str(msg.get("content") or "").strip()


def extract_candidates_via_llm(
    ledger_db: LedgerDB,
    *,
    api_key: str,
    base_url: str = "https://api.deepseek.com/v1",
    model: str = "deepseek-chat",
    min_priority: int = 75,
    min_candidate_id: Optional[int] = None,
    batch_size: int = 30,
    limit: int = 300,
    auto_publish: bool = False,
    dry_run: bool = False,
    timeout: float = 90.0,
) -> Dict[str, Any]:
    """直连 DeepSeek 等 OpenAI 兼容模型，批量提取 pending 候选并直接导入 ledger.db."""
    if not (api_key or "").strip():
        raise ValueError("未配置 LLM_API_KEY，无法调用大模型直连提取（可改用 extract-local 零 AI 模式）")

    cands, total_pending = ledger_db.list_candidates(
        status="pending",
        min_priority=min_priority,
        after_id=(int(min_candidate_id) - 1) if min_candidate_id is not None else None,
        limit=limit,
        offset=0,
    )

    if not cands:
        return {
            "provider_model": model,
            "dry_run": dry_run,
            "scanned_pending": 0,
            "total_pending_available": total_pending,
            "api_calls": 0,
            "valid_promises": 0,
            "created_items": 0,
            "merged_items": 0,
            "rejected_count": 0,
            "errors": [],
        }

    step = max(1, int(batch_size))
    api_calls = 0
    valid_total = 0
    created_total = 0
    merged_total = 0
    rejected_total = 0
    errors: List[str] = []
    detail_records: List[Dict[str, Any]] = []

    for i in range(0, len(cands), step):
        chunk: Sequence[Dict[str, Any]] = cands[i : i + step]
        cand_by_id = {int(c["id"]): c for c in chunk}
        user_body = "\n---\n".join(_format_compact_candidate(c) for c in chunk)
        api_calls += 1
        try:
            raw_text = call_openai_compatible_chat(
                api_key=api_key,
                base_url=base_url,
                model=model,
                system_prompt=_LLM_SYSTEM_PROMPT,
                user_prompt=user_body,
                timeout=timeout,
            )
            parsed = extract_json_records(raw_text)
        except Exception as exc:
            errors.append(f"chunk[{i}:{i + len(chunk)}] {exc}")
            continue

        seen_ids = set()
        normalized: List[Dict[str, Any]] = []
        for obj in parsed:
            if not isinstance(obj, dict) or "candidate_id" not in obj:
                continue
            try:
                cid = int(obj["candidate_id"])
            except (TypeError, ValueError):
                continue
            if obj.get("is_valid_promise") is False:
                seen_ids.add(cid)
                normalized.append(obj)
                continue
            seen_ids.add(cid)
            obj["is_valid_promise"] = True
            obj.setdefault("record_kind", "promise")
            obj.setdefault("promise_strength", "casual")
            obj.setdefault("mention_type", "origin")
            obj.setdefault("confidence", 0.85)
            normalized.append(obj)

        for c in chunk:
            cid = int(c["id"])
            if cid not in seen_ids:
                normalized.append(
                    {
                        "candidate_id": cid,
                        "is_valid_promise": False,
                        "reason": f"{model} 判定非有效欠账",
                    }
                )

        for rec in normalized:
            if len(detail_records) >= 80:
                break
            cid = int(rec.get("candidate_id") or 0)
            src = cand_by_id.get(cid, {})
            detail_records.append(
                {
                    "candidate_id": cid,
                    "is_valid_promise": bool(rec.get("is_valid_promise")),
                    "members": rec.get("members") or ([src.get("primary_speaker") or src.get("up_name")] if (src.get("primary_speaker") or src.get("up_name")) else []),
                    "category": rec.get("category") or "",
                    "work_title": rec.get("work_title") or "",
                    "summary": rec.get("summary") or "",
                    "reason": rec.get("reason") or "",
                    "quote": rec.get("quote") or src.get("hit_text") or "",
                    "pub_date": src.get("pub_date") or "",
                    "bvid": src.get("bvid") or "",
                    "page": int(src.get("page") or 1),
                    "start_sec": float(src.get("hit_start_sec") or 0.0),
                    "video_title": src.get("video_title") or "",
                }
            )

        if dry_run:
            valid_total += sum(1 for x in normalized if x.get("is_valid_promise"))
            rejected_total += sum(1 for x in normalized if not x.get("is_valid_promise"))
            continue

        imp = import_gemini_response(
            ledger_db,
            json.dumps(normalized, ensure_ascii=False),
            source_name=f"llm_api:{model}:chunk_{api_calls}",
            auto_publish=auto_publish,
        )
        valid_total += int(imp.get("valid_promises", 0))
        created_total += int(imp.get("created_items", 0))
        merged_total += int(imp.get("merged_items", 0))
        rejected_total += int(imp.get("rejected_count", 0))
        errors.extend(imp.get("errors", []))

    return {
        "provider_model": model,
        "base_url": base_url,
        "dry_run": dry_run,
        "scanned_pending": len(cands),
        "total_pending_available": total_pending,
        "api_calls": api_calls,
        "valid_promises": valid_total,
        "created_items": created_total,
        "merged_items": merged_total,
        "rejected_count": rejected_total,
        "records": detail_records,
        "errors": errors,
    }
