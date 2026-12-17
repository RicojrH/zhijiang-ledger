"""公网只读 API（/api/v1/*）— 可安全部署对外开放，无写操作."""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response

from zhijiang_ledger.announcements import load_announcements
from zhijiang_ledger.config import LedgerConfig, load_feedback_settings
from zhijiang_ledger.db import LedgerDB
from zhijiang_ledger.live_corpus import LiveSubtitleOverlay
from zhijiang_ledger.metrics import SiteMetricsDB
from zhijiang_ledger.miner import fetch_subtitle_context

from ..anti_scrape import extract_client_ip


def build_public_router(db: LedgerDB, cfg: LedgerConfig) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["Public Read-Only API"])
    overlay = LiveSubtitleOverlay(db, cfg.corpus_db_path)
    metrics_db = SiteMetricsDB(db.db_path.parent / "site_metrics.db")

    def _get_visitors(request: Request, *, track: bool) -> Dict[str, int]:
        try:
            if track:
                return metrics_db.record_visit(
                    extract_client_ip(request),
                    request.headers.get("user-agent", ""),
                )
            return metrics_db.get_summary()
        except Exception:
            return {"total_uv": 0, "total_pv": 0, "today_uv": 0, "today_pv": 0}

    def _build_meta() -> Dict[str, Any]:
        return {
            **cfg.meta,
            "site": {
                "name": "枝江记账本",
                "subtitle": "嘉然 · 贝拉 · 乃琳 · 向晚 · 心宜 · 思诺 全品类「已记账」立 Flag 档案馆",
                "feedback_url": cfg.feedback_url,
                "admin_enabled": cfg.enable_admin,
                "corpus_site_url": os.getenv("LEDGER_CORPUS_SITE_URL", "").strip(),
                "author_name": os.getenv("LEDGER_AUTHOR_NAME", "没品人类之一"),
                "author_bilibili_url": os.getenv(
                    "LEDGER_AUTHOR_BILI_URL", "https://space.bilibili.com/396896138"
                ),
                "github_url": os.getenv("LEDGER_GITHUB_URL", "https://github.com/RicojrH/zhijiang-ledger"),
            },
        }

    def _query_public_items(
        *,
        member: Optional[str],
        category: Optional[str],
        status: Optional[str],
        strength: Optional[str],
        year: Optional[str],
        q: str,
        sort: str,
        limit: int,
        offset: int,
    ) -> Dict[str, Any]:
        members = [x.strip() for x in member.split(",") if x.strip()] if member else None
        categories = [x.strip() for x in category.split(",") if x.strip()] if category else None
        statuses = [x.strip() for x in status.split(",") if x.strip()] if status else None
        items, total = db.query_items(
            public_only=True,
            members=members,
            categories=categories,
            statuses=statuses,
            strength=strength,
            year=year,
            q=q,
            sort=sort,
            limit=limit,
            offset=offset,
            include_context=False,
        )
        overlay.apply_live_quotes_to_items(items)
        return {"total": total, "limit": limit, "offset": offset, "items": items}

    @router.get("/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "corpus_available": cfg.corpus_db_path.exists(),
            "admin_enabled": cfg.enable_admin,
        }

    @router.get("/config", summary="读取可即时热更新的一键反馈引导开关")
    def get_config(response: Response) -> Dict[str, Any]:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return load_feedback_settings()

    @router.get("/meta")
    def get_meta() -> Dict[str, Any]:
        return _build_meta()

    @router.get("/announcements", summary="站点公告与更新动态（实时读取 config/announcements.json）")
    def get_announcements(response: Response) -> Dict[str, Any]:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return {"items": load_announcements(cfg.project_root)}

    @router.get("/stats")
    def get_stats(
        request: Request,
        response: Response,
        track: bool = Query(default=False, description="是否将本次请求计入页面访问统计"),
    ) -> Dict[str, Any]:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        stats = dict(overlay.get_cached_public_stats())
        stats["visitors"] = _get_visitors(request, track=track)
        stats["announcements"] = load_announcements(cfg.project_root)
        return stats

    @router.get("/bootstrap")
    def get_bootstrap(
        request: Request,
        response: Response,
        member: Optional[str] = Query(default=None),
        category: Optional[str] = Query(default=None),
        status: Optional[str] = Query(default=None),
        strength: Optional[str] = Query(default=None),
        year: Optional[str] = Query(default=None),
        q: str = Query(default=""),
        sort: str = Query(default="newest"),
        limit: int = Query(default=20, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        track: bool = Query(default=False, description="是否将本次首屏加载计入页面访问统计"),
    ) -> Dict[str, Any]:
        """首屏聚合接口：一次请求返回 meta + stats + 首屏 items，减少串行 RTT."""
        page_data = _query_public_items(
            member=member,
            category=category,
            status=status,
            strength=strength,
            year=year,
            q=q,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        stats = dict(overlay.get_cached_public_stats())
        stats["visitors"] = _get_visitors(request, track=track)
        anns = load_announcements(cfg.project_root)
        stats["announcements"] = anns
        return {
            "meta": _build_meta(),
            "stats": stats,
            "announcements": anns,
            **page_data,
        }

    @router.get("/items")
    def list_items(
        member: Optional[str] = Query(default=None, description="成员多选，逗号分隔如 嘉然,乃琳"),
        category: Optional[str] = Query(default=None, description="品类多选，逗号分隔如 song,dance"),
        status: Optional[str] = Query(default=None, description="状态多选，逗号分隔如 owed,fulfilled"),
        strength: Optional[str] = Query(default=None, description="承诺强度 firm|casual|tease"),
        year: Optional[str] = Query(default=None, description="立账年份 YYYY"),
        q: str = Query(default="", description="搜索歌名/事项/原话/BV号"),
        sort: str = Query(default="newest", description="newest|oldest|most_mentioned|recently_fulfilled"),
        limit: int = Query(default=30, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> Dict[str, Any]:
        return _query_public_items(
            member=member,
            category=category,
            status=status,
            strength=strength,
            year=year,
            q=q,
            sort=sort,
            limit=limit,
            offset=offset,
        )

    @router.get("/items/{item_id}")
    def get_item(item_id: int) -> Dict[str, Any]:
        item = db.get_item(item_id, include_unverified_fulfillments=False)
        if not item or not item["is_public"] or item["status"] in ("pending_review", "rejected"):
            raise HTTPException(status_code=404, detail="欠账条目不存在或未公开")
        return overlay.enrich_item_live(item)

    @router.get("/context")
    def get_live_context(
        bvid: str = Query(..., min_length=6),
        page: int = Query(default=1, ge=1),
        t: float = Query(..., ge=0.0),
        before: float = Query(default=45.0, ge=5.0, le=120.0),
        after: float = Query(default=30.0, ge=5.0, le=120.0),
    ) -> Dict[str, Any]:
        """按需只读从《枝江数据库》实时拉取前后上下文（若无主库则优雅降级）."""
        if not cfg.corpus_db_path.exists():
            return {"available": False, "lines": []}
        lines = fetch_subtitle_context(
            cfg.corpus_db_path, bvid.strip(), page, t, before_sec=before, after_sec=after
        )
        return {"available": True, "bvid": bvid, "page": page, "center_sec": t, "lines": lines}

    return router
