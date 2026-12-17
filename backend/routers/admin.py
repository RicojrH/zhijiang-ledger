"""本地审校、挖掘与 Gemini 网页版工作台私有 API（/api/v1/admin/*）."""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from zhijiang_ledger.announcements import load_announcements, save_announcements
from zhijiang_ledger.auto_reviewer import auto_review_items
from zhijiang_ledger.cloud_ops import (
    load_cloud_config,
    save_cloud_config,
    setup_ssh_key,
    sync_ledger_to_cloud,
)
from zhijiang_ledger.config import LedgerConfig
from zhijiang_ledger.db import LedgerDB
from zhijiang_ledger.live_corpus import LiveSubtitleOverlay
from zhijiang_ledger.gemini_bridge import (
    GEMINI_SYSTEM_PROMPT,
    apply_gemini_review,
    build_gemini_review_package,
    export_gemini_batches,
    format_candidates_for_gemini,
    import_gemini_response,
)
from zhijiang_ledger.llm_extractor import call_openai_compatible_chat, extract_candidates_via_llm
from zhijiang_ledger.local_extractor import extract_candidates_locally
from zhijiang_ledger.matcher import lookup_bvid_info, match_fulfillments_from_corpus
from zhijiang_ledger.miner import fetch_subtitle_context, mine_candidates
from zhijiang_ledger.updater import (
    audit_ledger_health,
    backfill_missing_contexts,
    get_sync_overview,
    run_one_click_update,
)


class ItemCreateReq(BaseModel):
    members: Any
    category: str = "other"
    work_title: str
    status: str = "owed"
    promise_strength: str = "casual"
    first_promised_date: str = ""
    summary: str = ""
    note: str = ""
    tags: List[str] = Field(default_factory=list)
    aliases: List[str] = Field(default_factory=list)
    mention: Optional[Dict[str, Any]] = None
    fulfillment: Optional[Dict[str, Any]] = None


class ItemPatchReq(BaseModel):
    members: Optional[Any] = None
    category: Optional[str] = None
    work_title: Optional[str] = None
    work_aliases: Optional[List[str]] = None
    status: Optional[str] = None
    promise_strength: Optional[str] = None
    first_promised_date: Optional[str] = None
    fulfilled_date: Optional[str] = None
    summary: Optional[str] = None
    note: Optional[str] = None
    tags: Optional[List[str]] = None
    is_public: Optional[bool] = None


class MentionCreateReq(BaseModel):
    mention_type: str = "remind"
    bvid: str = ""
    page: int = 1
    start_sec: float = 0.0
    pub_date: str = ""
    up_name: str = ""
    speaker_name: str = ""
    video_title: str = ""
    quote: str = ""


class MentionPatchReq(BaseModel):
    mention_type: Optional[str] = None
    bvid: Optional[str] = None
    page: Optional[int] = None
    start_sec: Optional[float] = None
    pub_date: Optional[str] = None
    up_name: Optional[str] = None
    speaker_name: Optional[str] = None
    video_title: Optional[str] = None
    quote: Optional[str] = None


_BVID_EXTRACT_RE = re.compile(r"(BV1[0-9A-Za-z]{9,12})")


def _normalize_bili_link_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
    """若 bvid 字段粘贴了完整 B 站链接（含 ?p=2&t=123），自动拆解出 BV 号、分 P 与起始秒数."""
    raw_bv = str(payload.get("bvid") or "").strip()
    if not raw_bv:
        return payload
    m = _BVID_EXTRACT_RE.search(raw_bv)
    if not m:
        return payload
    out = dict(payload)
    out["bvid"] = m.group(1)
    if "://" in raw_bv or "?" in raw_bv:
        qs = parse_qs(urlsplit(raw_bv).query, keep_blank_values=False)
        if qs.get("p") and str(qs["p"][0]).isdigit() and not payload.get("_explicit_page"):
            out["page"] = max(1, int(qs["p"][0]))
        if qs.get("t"):
            try:
                t_val = float(qs["t"][0])
                if t_val >= 0 and (payload.get("start_sec") in (None, 0, 0.0)):
                    out["start_sec"] = t_val
            except Exception:
                pass
    return out


class FulfillmentCreateReq(BaseModel):
    fulfill_type: str = "live_replay"
    bvid: str = ""
    page: int = 1
    start_sec: float = 0.0
    url: str = ""
    title: str = ""
    pub_date: str = ""
    note: str = ""
    verified: bool = True
    mark_fulfilled: bool = True


class MergeReq(BaseModel):
    source_id: int


class MineReq(BaseModel):
    since_date: Optional[str] = None
    until_date: Optional[str] = None
    members: Optional[List[str]] = None
    tiers: List[str] = Field(default_factory=lambda: ["tier1", "tier2", "tier3"])
    min_priority: int = 70
    limit_episodes: int = 0


class ExportBatchReq(BaseModel):
    batch_size: int = 25
    max_batches: int = 10
    min_priority: int = 75
    category_hint: Optional[str] = None
    member: Optional[str] = None
    only_pending: bool = True


class ImportGeminiReq(BaseModel):
    raw_text: str
    source_name: str = "admin_web_paste"
    auto_publish: bool = False
    run_auto_review: bool = True
    approve_min_conf: float = 0.85
    refresh_static: bool = True


class ApplyGeminiReviewReq(BaseModel):
    raw_text: str
    dry_run: bool = False
    refresh_static: bool = True


class OneClickUpdateReq(BaseModel):
    incremental: bool = True
    since_date: Optional[str] = None
    min_priority: int = 70
    export_batch_size: int = 25
    export_max_batches: int = 5
    approve_min_conf: float = 0.85
    run_mine: bool = True
    run_local_extract: bool = True
    run_match: bool = True
    run_auto_review: bool = True
    run_export_batches: bool = True
    run_export_static: bool = True


class LlmConfigReq(BaseModel):
    api_key: Optional[str] = None
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-chat"
    clear_key: bool = False


class LlmTestReq(BaseModel):
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None


class LocalExtractReq(BaseModel):
    min_priority: int = 75
    limit: int = 500
    auto_publish: bool = False
    dry_run: bool = False
    run_auto_review: bool = True
    refresh_static: bool = True


class LlmExtractReq(BaseModel):
    min_priority: int = 75
    batch_size: int = 30
    limit: int = 300
    auto_publish: bool = False
    dry_run: bool = False
    run_auto_review: bool = True
    refresh_static: bool = True


class AutoReviewReq(BaseModel):
    approve_min_conf: float = 0.85
    reject_max_conf: float = 0.55
    merge_similarity: float = 0.88
    auto_match_fulfillments: bool = True
    auto_verify_fulfill_score: float = 0.90
    dry_run: bool = False


class BatchStatusReq(BaseModel):
    item_ids: List[int]
    status: str


class CloudConfigReq(BaseModel):
    cloud_host: str = Field(min_length=1, description="例如 root@47.xx.xx.xx")
    cloud_app_dir: str = Field(default="/opt/zhijiang-ledger")
    public_url: str = Field(default="https://zjdb.mprlzy.top/ledger")
    service_name: str = Field(default="zhijiang-ledger")


class SshKeySetupReq(BaseModel):
    cloud_host: Optional[str] = None
    ssh_password: str = Field(min_length=1, description="仅本次请求内存使用，绝不落盘")


class AnnouncementItemModel(BaseModel):
    id: str = Field(default="")
    tag: str = Field(default="公告", max_length=24)
    level: str = Field(default="info", pattern="^(info|change|warn|danger|purple|pink|teal|gray)$")
    date: str = Field(default="", max_length=20)
    pinned: bool = Field(default=False)
    active: bool = Field(default=True)
    content: str = Field(default="", max_length=500)


class AnnouncementsSaveRequest(BaseModel):
    items: List[AnnouncementItemModel] = Field(default_factory=list)


class CloudPushReq(BaseModel):
    mode: str = Field(
        default="db_sync_only",
        pattern="^(announcements_only|db_sync_only|code_only|code_and_db|full_sync|full_overwrite)$",
    )
    ssh_password: Optional[str] = Field(default=None, description="未配置免密密钥时临时传入，绝不落盘")


def build_admin_router(db: LedgerDB, cfg: LedgerConfig) -> APIRouter:
    router = APIRouter(prefix="/api/v1/admin", tags=["Local Admin & Gemini Workbench"])
    overlay = LiveSubtitleOverlay(db, cfg.corpus_db_path)

    cloud_lock = threading.Lock()
    cloud_state: Dict[str, Any] = {
        "running": False,
        "mode": "",
        "logs": [],
        "last_summary": "",
        "last_error": "",
        "last_finished_at": None,
        "live_stats": None,
    }

    def _cloud_log(msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with cloud_lock:
            cloud_state["logs"].append(f"[{ts}] {msg}")
            if len(cloud_state["logs"]) > 400:
                cloud_state["logs"] = cloud_state["logs"][-400:]

    @router.get("/stats")
    def admin_stats() -> Dict[str, Any]:
        stats = db.get_stats(include_admin=True)
        stats["corpus_db_path"] = str(cfg.corpus_db_path)
        stats["corpus_available"] = cfg.corpus_db_path.exists()
        stats["ledger_db_path"] = str(cfg.ledger_db_path)
        stats["exports_dir"] = str(cfg.exports_dir)
        return stats

    @router.get("/items")
    def admin_list_items(
        status: Optional[str] = Query(default=None),
        member: Optional[str] = Query(default=None),
        category: Optional[str] = Query(default=None),
        has_unverified_fulfillment: bool = Query(default=False),
        q: str = Query(default=""),
        sort: str = Query(default="newest"),
        limit: int = Query(default=40, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> Dict[str, Any]:
        statuses = [x.strip() for x in status.split(",") if x.strip()] if status else None
        members = [x.strip() for x in member.split(",") if x.strip()] if member else None
        categories = [x.strip() for x in category.split(",") if x.strip()] if category else None
        items, total = db.query_items(
            public_only=False,
            statuses=statuses,
            members=members,
            categories=categories,
            has_unverified_fulfillment=has_unverified_fulfillment,
            q=q,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        overlay.apply_live_quotes_to_items(items)
        return {"total": total, "items": items}

    @router.post("/items")
    def admin_create_item(req: ItemCreateReq) -> Dict[str, Any]:
        mention = req.mention
        if not mention and req.first_promised_date:
            mention = None
        item_id, merged = db.create_or_merge_item(
            members=req.members,
            category=req.category,
            work_title=req.work_title,
            status=req.status,
            promise_strength=req.promise_strength,
            summary=req.summary,
            note=req.note,
            tags=req.tags,
            aliases=req.aliases,
            source_type="manual",
            confidence=1.0,
            mention=mention,
            fulfillment=req.fulfillment,
            auto_merge=False,
        )
        if req.first_promised_date:
            db.update_item(item_id, {"first_promised_date": req.first_promised_date})
        return {"id": item_id, "merged": merged, "item": db.get_item(item_id)}

    @router.patch("/items/{item_id}")
    def admin_patch_item(item_id: int, req: ItemPatchReq) -> Dict[str, Any]:
        item = db.update_item(item_id, req.model_dump(exclude_unset=True))
        if not item:
            raise HTTPException(status_code=404, detail="条目不存在")
        return item

    @router.delete("/items/{item_id}")
    def admin_delete_item(item_id: int) -> Dict[str, Any]:
        if not db.delete_item(item_id):
            raise HTTPException(status_code=404, detail="条目不存在")
        return {"deleted": True, "id": item_id}

    @router.post("/items/{target_id}/merge")
    def admin_merge_items(target_id: int, req: MergeReq) -> Dict[str, Any]:
        merged = db.merge_items(target_id, req.source_id)
        if not merged:
            raise HTTPException(status_code=404, detail="目标或来源条目不存在")
        return merged

    @router.post("/items/{item_id}/mentions")
    def admin_add_mention(item_id: int, req: MentionCreateReq) -> Dict[str, Any]:
        payload = _normalize_bili_link_fields(req.model_dump())
        if payload.get("bvid") and cfg.corpus_db_path.exists():
            ctx = fetch_subtitle_context(
                cfg.corpus_db_path,
                payload["bvid"],
                int(payload.get("page") or 1),
                float(payload.get("start_sec") or 0.0),
            )
            if ctx:
                payload["context_snapshot"] = ctx
        item = db.add_mention(item_id, payload)
        if not item:
            raise HTTPException(status_code=404, detail="条目不存在")
        return item

    @router.patch("/mentions/{mention_id}")
    def admin_patch_mention(mention_id: int, req: MentionPatchReq) -> Dict[str, Any]:
        payload = _normalize_bili_link_fields(req.model_dump(exclude_unset=True))
        ctx_snap = None
        if payload.get("bvid") and cfg.corpus_db_path.exists():
            ctx = fetch_subtitle_context(
                cfg.corpus_db_path,
                str(payload["bvid"]),
                int(payload.get("page") or 1),
                float(payload.get("start_sec") or 0.0),
            )
            if ctx:
                ctx_snap = ctx
        item = db.update_mention(mention_id, payload, context_snapshot=ctx_snap)
        if not item:
            raise HTTPException(status_code=404, detail="证据不存在")
        return item

    @router.delete("/mentions/{mention_id}")
    def admin_delete_mention(mention_id: int) -> Dict[str, Any]:
        if not db.delete_mention(mention_id):
            raise HTTPException(status_code=404, detail="证据不存在")
        return {"deleted": True}

    @router.post("/items/{item_id}/fulfillments")
    def admin_add_fulfillment(item_id: int, req: FulfillmentCreateReq) -> Dict[str, Any]:
        fid = db.add_fulfillment(
            item_id,
            req.model_dump(exclude={"mark_fulfilled"}),
            mark_fulfilled_if_verified=req.mark_fulfilled,
        )
        return {"fulfillment_id": fid, "item": db.get_item(item_id)}

    @router.post("/fulfillments/{fulfillment_id}/verify")
    def admin_verify_fulfillment(
        fulfillment_id: int,
        verified: bool = Query(default=True),
        auto_mark_fulfilled: bool = Query(default=True),
    ) -> Dict[str, Any]:
        if not db.verify_fulfillment(fulfillment_id, verified=verified, auto_mark_fulfilled=auto_mark_fulfilled):
            raise HTTPException(status_code=404, detail="成果记录不存在")
        return {"ok": True, "fulfillment_id": fulfillment_id, "verified": verified}

    @router.delete("/fulfillments/{fulfillment_id}")
    def admin_delete_fulfillment(fulfillment_id: int) -> Dict[str, Any]:
        if not db.delete_fulfillment(fulfillment_id):
            raise HTTPException(status_code=404, detail="成果记录不存在")
        return {"deleted": True}

    # --- 挖掘 & Gemini 网页版桥接 ---
    @router.post("/mine")
    def admin_mine(req: MineReq) -> Dict[str, Any]:
        if not cfg.corpus_db_path.exists():
            raise HTTPException(status_code=400, detail=f"找不到《枝江数据库》文件: {cfg.corpus_db_path}")
        return mine_candidates(
            cfg.corpus_db_path,
            db,
            since_date=req.since_date,
            until_date=req.until_date,
            members=req.members,
            tiers=req.tiers,
            min_priority=req.min_priority,
            limit_episodes=req.limit_episodes,
        )

    @router.get("/gemini/prompt")
    def admin_get_prompt() -> Dict[str, Any]:
        return {"prompt": GEMINI_SYSTEM_PROMPT.strip()}

    @router.post("/gemini/export-batches")
    def admin_export_batches(req: ExportBatchReq) -> Dict[str, Any]:
        return export_gemini_batches(
            db,
            cfg.exports_dir,
            batch_size=req.batch_size,
            max_batches=req.max_batches,
            min_priority=req.min_priority,
            category_hint=req.category_hint,
            member=req.member,
            only_pending=req.only_pending,
        )

    @router.get("/gemini/batches")
    def admin_list_batches() -> Dict[str, Any]:
        return {"batches": db.list_batches(), "exports_dir": str(cfg.exports_dir)}

    @router.get("/gemini/batches/{batch_name}")
    def admin_get_batch_text(batch_name: str) -> Dict[str, Any]:
        # 优先读已导出文件；若不存在则从数据库实时重生成
        safe_name = Path(batch_name).name
        p = cfg.exports_dir / safe_name
        if p.exists():
            text = p.read_text(encoding="utf-8")
        else:
            cands, _ = db.list_candidates(batch_name=safe_name, limit=200)
            if not cands:
                raise HTTPException(status_code=404, detail="未找到该批次")
            text = format_candidates_for_gemini(cands, include_prompt=True)
        return {"batch_name": safe_name, "text": text, "char_count": len(text)}

    @router.post("/gemini/import")
    def admin_import_gemini(req: ImportGeminiReq) -> Dict[str, Any]:
        try:
            res = import_gemini_response(
                db,
                req.raw_text,
                source_name=req.source_name,
                auto_publish=req.auto_publish,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if req.run_auto_review and not req.auto_publish:
            res["auto_review"] = auto_review_items(
                db,
                cfg.corpus_db_path,
                approve_min_conf=req.approve_min_conf,
                auto_match_fulfillments=True,
                dry_run=False,
            )
        res["backfill"] = backfill_missing_contexts(
            db, cfg.corpus_db_path if cfg.corpus_db_path.exists() else None, dry_run=False
        )
        if req.refresh_static:
            out = cfg.project_root / "frontend" / "data" / "ledger_snapshot.json"
            snap = db.export_public_snapshot(out, cfg.meta)
            res["static_snapshot"] = {"total": snap["total"], "generated_at": snap["generated_at"]}
        return res

    @router.get("/gemini/review-pack")
    def admin_get_gemini_review_pack(
        scope: str = Query(default="pending_review", description="pending_review | public | all_active"),
        member: Optional[str] = Query(default=None),
        limit: int = Query(default=40, ge=1, le=100),
    ) -> Dict[str, Any]:
        return build_gemini_review_package(db, scope=scope, member=member, limit=limit)

    @router.post("/gemini/apply-review")
    def admin_apply_gemini_review(req: ApplyGeminiReviewReq) -> Dict[str, Any]:
        try:
            res = apply_gemini_review(db, req.raw_text, dry_run=req.dry_run)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not req.dry_run:
            res["backfill"] = backfill_missing_contexts(
                db, cfg.corpus_db_path if cfg.corpus_db_path.exists() else None, dry_run=False
            )
            if req.refresh_static:
                out = cfg.project_root / "frontend" / "data" / "ledger_snapshot.json"
                snap = db.export_public_snapshot(out, cfg.meta)
                res["static_snapshot"] = {"total": snap["total"], "generated_at": snap["generated_at"]}
        return res

    @router.get("/sync-overview")
    def admin_sync_overview() -> Dict[str, Any]:
        return get_sync_overview(db, cfg)

    @router.get("/health-audit")
    def admin_health_audit(fix: bool = Query(default=False)) -> Dict[str, Any]:
        repaired = (
            backfill_missing_contexts(db, cfg.corpus_db_path if cfg.corpus_db_path.exists() else None, dry_run=False)
            if fix
            else None
        )
        health = audit_ledger_health(db, cfg.corpus_db_path if cfg.corpus_db_path.exists() else None)
        if repaired is not None:
            health["repaired"] = repaired
        return health

    @router.post("/one-click-update")
    def admin_one_click_update(req: OneClickUpdateReq) -> Dict[str, Any]:
        return run_one_click_update(
            db,
            cfg,
            incremental=req.incremental,
            since_date=req.since_date,
            min_priority=req.min_priority,
            export_batch_size=req.export_batch_size,
            export_max_batches=req.export_max_batches,
            approve_min_conf=req.approve_min_conf,
            run_mine=req.run_mine,
            run_local_extract=req.run_local_extract,
            run_match=req.run_match,
            run_auto_review=req.run_auto_review,
            run_export_batches=req.run_export_batches,
            run_export_static=req.run_export_static,
        )

    # --- DeepSeek / 国内大模型配置、连通测试与直连/零AI提取 ---
    def _mask_key(key: str) -> str:
        k = (key or "").strip()
        if not k:
            return ""
        if len(k) <= 8:
            return k[:2] + "****"
        return f"{k[:6]}****{k[-4:]}"

    def _upsert_env_file(env_path: Path, updates: Dict[str, str]) -> None:
        lines: List[str] = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
        remaining = dict(updates)
        new_lines: List[str] = []
        for raw in lines:
            stripped = raw.strip()
            if stripped and not stripped.startswith("#") and "=" in raw:
                k = raw.split("=", 1)[0].strip()
                if k in remaining:
                    new_lines.append(f"{k}={remaining.pop(k)}")
                    continue
            new_lines.append(raw)
        for k, v in remaining.items():
            new_lines.append(f"{k}={v}")
        env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    @router.get("/llm/config")
    def admin_get_llm_config() -> Dict[str, Any]:
        return {
            "configured": bool(cfg.llm_api_key),
            "api_key_masked": _mask_key(cfg.llm_api_key),
            "base_url": cfg.llm_base_url,
            "model": cfg.llm_model,
        }

    @router.post("/llm/config")
    def admin_save_llm_config(req: LlmConfigReq) -> Dict[str, Any]:
        new_key = "" if req.clear_key else ((req.api_key or "").strip() or cfg.llm_api_key)
        new_url = (req.base_url or "https://api.deepseek.com/v1").strip()
        new_model = (req.model or "deepseek-chat").strip()
        cfg.llm_api_key = new_key
        cfg.llm_base_url = new_url
        cfg.llm_model = new_model
        _upsert_env_file(
            cfg.project_root / ".env",
            {
                "LLM_API_KEY": new_key,
                "LLM_BASE_URL": new_url,
                "LLM_MODEL": new_model,
            },
        )
        return {
            "ok": True,
            "configured": bool(cfg.llm_api_key),
            "api_key_masked": _mask_key(cfg.llm_api_key),
            "base_url": cfg.llm_base_url,
            "model": cfg.llm_model,
        }

    @router.post("/llm/test")
    def admin_test_llm(req: LlmTestReq) -> Dict[str, Any]:
        api_key = (req.api_key or "").strip() or cfg.llm_api_key
        base_url = (req.base_url or "").strip() or cfg.llm_base_url
        model = (req.model or "").strip() or cfg.llm_model
        if not api_key:
            raise HTTPException(status_code=400, detail="请先填写 API Key")
        try:
            reply = call_openai_compatible_chat(
                api_key=api_key,
                base_url=base_url,
                model=model,
                system_prompt="你是连通性测试助手。",
                user_prompt="请只回复两个字母：OK",
                timeout=20.0,
            )
            return {"ok": True, "model": model, "base_url": base_url, "reply": reply[:60]}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"连通测试失败: {exc}") from exc

    @router.post("/extract/local")
    def admin_extract_local(req: LocalExtractReq) -> Dict[str, Any]:
        res = extract_candidates_locally(
            db,
            min_priority=req.min_priority,
            limit=req.limit,
            auto_publish=req.auto_publish,
            dry_run=req.dry_run,
        )
        if not req.dry_run and req.run_auto_review and res.get("created_items", 0) > 0:
            res["auto_review"] = auto_review_items(
                db,
                cfg.corpus_db_path if cfg.corpus_db_path.exists() else None,
                auto_match_fulfillments=cfg.corpus_db_path.exists(),
                dry_run=False,
            )
        if not req.dry_run and req.refresh_static:
            out = cfg.project_root / "frontend" / "data" / "ledger_snapshot.json"
            snap = db.export_public_snapshot(out, cfg.meta)
            res["snapshot_total"] = snap["total"]
        return res

    @router.post("/extract/llm")
    def admin_extract_llm(req: LlmExtractReq) -> Dict[str, Any]:
        if not cfg.llm_api_key:
            raise HTTPException(status_code=400, detail="未配置 LLM_API_KEY，请先在「模型与云端设置」中保存 Key")
        res = extract_candidates_via_llm(
            db,
            api_key=cfg.llm_api_key,
            base_url=cfg.llm_base_url,
            model=cfg.llm_model,
            min_priority=req.min_priority,
            batch_size=req.batch_size,
            limit=req.limit,
            auto_publish=req.auto_publish,
            dry_run=req.dry_run,
        )
        if not req.dry_run and req.run_auto_review and res.get("created_items", 0) > 0:
            res["auto_review"] = auto_review_items(
                db,
                cfg.corpus_db_path if cfg.corpus_db_path.exists() else None,
                auto_match_fulfillments=cfg.corpus_db_path.exists(),
                dry_run=False,
            )
        if not req.dry_run and req.refresh_static:
            out = cfg.project_root / "frontend" / "data" / "ledger_snapshot.json"
            snap = db.export_public_snapshot(out, cfg.meta)
            res["snapshot_total"] = snap["total"]
        return res

    @router.post("/auto-review")
    def admin_auto_review(req: AutoReviewReq) -> Dict[str, Any]:
        return auto_review_items(
            db,
            cfg.corpus_db_path,
            approve_min_conf=req.approve_min_conf,
            reject_max_conf=req.reject_max_conf,
            merge_similarity=req.merge_similarity,
            auto_match_fulfillments=req.auto_match_fulfillments,
            auto_verify_fulfill_score=req.auto_verify_fulfill_score,
            dry_run=req.dry_run,
        )

    @router.post("/items/batch-status")
    def admin_batch_status(req: BatchStatusReq) -> Dict[str, Any]:
        updated = 0
        for iid in req.item_ids:
            if db.update_item(int(iid), {"status": req.status}):
                updated += 1
        return {"updated": updated, "status": req.status}

    # --- 还债自动匹配 & BV 信息查询 & 静态快照导出 ---
    @router.post("/match-fulfillments")
    def admin_match_fulfillments() -> Dict[str, Any]:
        if not cfg.corpus_db_path.exists():
            raise HTTPException(status_code=400, detail=f"找不到《枝江数据库》文件: {cfg.corpus_db_path}")
        return match_fulfillments_from_corpus(cfg.corpus_db_path, db)

    @router.get("/lookup-bvid")
    def admin_lookup_bvid(q: str = Query(..., min_length=6)) -> Dict[str, Any]:
        try:
            return lookup_bvid_info(q)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/export-static")
    def admin_export_static() -> Dict[str, Any]:
        out = cfg.project_root / "frontend" / "data" / "ledger_snapshot.json"
        snap = db.export_public_snapshot(out, cfg.meta)
        return {"ok": True, "path": str(out), "total": snap["total"], "generated_at": snap["generated_at"]}

    # --- 一键云端推送（仅本地管理模式可用） ---
    @router.get("/cloud/config")
    def admin_get_cloud_config() -> Dict[str, Any]:
        return load_cloud_config(cfg.project_root)

    @router.post("/cloud/config")
    def admin_save_cloud_config(req: CloudConfigReq) -> Dict[str, Any]:
        return save_cloud_config(
            cfg.project_root,
            cloud_host=req.cloud_host,
            cloud_app_dir=req.cloud_app_dir,
            public_url=req.public_url,
            service_name=req.service_name,
        )

    @router.post("/cloud/setup-ssh-key")
    def admin_setup_ssh_key(req: SshKeySetupReq) -> Dict[str, Any]:
        conf = load_cloud_config(cfg.project_root)
        target_host = (req.cloud_host or conf.get("cloud_host") or "").strip()
        if not target_host:
            raise HTTPException(status_code=400, detail="请先填写云端服务器地址")
        logs: List[str] = []
        try:
            res = setup_ssh_key(target_host, req.ssh_password, logs.append)
            return {**res, "logs": logs, "config": load_cloud_config(cfg.project_root)}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/cloud/run")
    def admin_run_cloud_push(req: CloudPushReq) -> Dict[str, Any]:
        conf = load_cloud_config(cfg.project_root)
        if not conf.get("cloud_host"):
            raise HTTPException(status_code=400, detail="请先配置并保存云端服务器地址")
        with cloud_lock:
            if cloud_state["running"]:
                raise HTTPException(status_code=409, detail="当前已有云端同步任务正在运行，请稍候")
            cloud_state["running"] = True
            cloud_state["mode"] = req.mode
            cloud_state["logs"] = []
            cloud_state["last_summary"] = ""
            cloud_state["last_error"] = ""

        mem_pwd = req.ssh_password

        def _worker() -> None:
            mode_names = {
                "announcements_only": "仅发布站点公告",
                "db_sync_only": "增量热同步账本数据",
                "code_only": "仅拉取云端代码",
                "code_and_db": "拉取代码 + 增量热同步数据",
                "full_sync": "一键增量更新并增量同步上云",
                "full_overwrite": "全量覆盖数据库并重启",
            }
            try:
                res = sync_ledger_to_cloud(
                    db,
                    cfg,
                    conf,
                    mode=req.mode,
                    password=mem_pwd,
                    log_cb=_cloud_log,
                )
                ls = res.get("live_stats") or {}
                summary = f"{mode_names.get(req.mode, req.mode)}完成（耗时 {res.get('elapsed_sec', 0)}s）"
                if ls:
                    summary += f" · 线上共 {ls.get('total_items', 0)} 笔，履约率 {ls.get('overall_fulfillment_rate', 0)}%"
                with cloud_lock:
                    cloud_state["last_summary"] = summary
                    cloud_state["live_stats"] = res.get("live_stats")
            except Exception as exc:
                err_msg = str(exc).strip() or repr(exc)
                _cloud_log(f"❌ 任务失败：{err_msg}")
                with cloud_lock:
                    cloud_state["last_error"] = err_msg
                    cloud_state["last_summary"] = f"失败：{err_msg}"
            finally:
                with cloud_lock:
                    cloud_state["running"] = False
                    cloud_state["last_finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True, "mode": req.mode}

    @router.get("/cloud/status")
    def admin_cloud_status() -> Dict[str, Any]:
        with cloud_lock:
            return dict(cloud_state)

    @router.get("/announcements", summary="读取本地 config/announcements.json 全部公告（含未生效）")
    def admin_get_announcements() -> Dict[str, Any]:
        return {"items": load_announcements(cfg.project_root, include_inactive=True)}

    @router.put("/announcements", summary="保存公告列表至本地 config/announcements.json")
    def admin_save_announcements(body: AnnouncementsSaveRequest) -> Dict[str, Any]:
        saved = save_announcements(cfg.project_root, [it.model_dump() for it in body.items])
        return {"saved": True, "items": saved}

    return router
