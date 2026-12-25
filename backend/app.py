"""FastAPI 后端主入口：与《枝江数据库》保持一致的前后端分离架构.

严格区分「公网只读部署模式」与「本地审校工作台模式」：
  - 本地开发与审校（挂载 /api/v1/* + /api/v1/admin/* + /admin + /debug）：
      python run.py serve
      或 uvicorn backend.app:local_app --host 127.0.0.1 --port 8010

  - 云端公网只读部署（仅挂载 /api/v1/*，零写操作、零管理路由、开启轻量反爬限流）：
      uvicorn backend.app:public_app --host 127.0.0.1 --port 8010 --workers 2
      若与《枝江数据库》合署在同一域名（如 https://zjdb.mprlzy.top/ledger/），
      Caddy/Nginx 使用 handle_path /ledger/* 或 rewrite 剥离前缀反代即可，
      前端与后端均原生支持根路径与任意子路径部署。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from zhijiang_ledger.config import LedgerConfig, load_config
from zhijiang_ledger.db import LedgerDB

from .anti_scrape import AntiScrapeConfig, AntiScrapeMiddleware, ROBOTS_TXT_CONTENT
from .routers.public import build_public_router


def create_app(
    *,
    enable_admin: Optional[bool] = None,
    serve_frontend: Optional[bool] = None,
    anti_scrape: Optional[bool] = None,
    cfg: Optional[LedgerConfig] = None,
) -> FastAPI:
    config = cfg or load_config()
    if enable_admin is None:
        enable_admin = config.enable_admin
    else:
        config.enable_admin = enable_admin

    if serve_frontend is None:
        serve_frontend = os.getenv("LEDGER_SERVE_FRONTEND", "1").strip().lower() not in (
            "0", "false", "no", "off"
        )

    enable_docs_env = os.getenv("LEDGER_ENABLE_DOCS", "").strip().lower()
    enable_docs = bool(enable_admin) if not enable_docs_env else enable_docs_env not in ("0", "false", "no", "off")

    anti_scrape_cfg = AntiScrapeConfig.from_env(
        default_enabled=not enable_admin,
        enabled_override=anti_scrape,
    )

    db = LedgerDB(config.ledger_db_path)

    app = FastAPI(
        title="枝江记账本 - Backend API",
        version="1.1.0",
        description="前后端分离架构：公网模式仅暴露只读 /api/v1/* 接口，支持与《枝江数据库》同域子路径合署。",
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )

    app.add_middleware(AntiScrapeMiddleware, config=anti_scrape_cfg)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"] if enable_admin else ["GET", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.get("/robots.txt", include_in_schema=False)
    def robots_txt() -> PlainTextResponse:
        return PlainTextResponse(ROBOTS_TXT_CONTENT, media_type="text/plain; charset=utf-8")

    # 1. 公网只读 API（始终挂载）
    app.include_router(build_public_router(db, config))

    # 2. 本地后端运维台与私有管理 API（云端 public_app 彻底不加载，且不放入 frontend/ 目录）
    frontend_dir: Path = config.project_root / "frontend"
    debug_console_path = Path(__file__).resolve().parent / "debug_console.html"
    if enable_admin:
        from .routers.admin import build_admin_router

        app.include_router(build_admin_router(db, config))

        if debug_console_path.exists():
            @app.get("/debug", response_class=HTMLResponse, include_in_schema=False)
            @app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
            def serve_debug_console() -> str:
                return debug_console_path.read_text(encoding="utf-8")

    # 3. 公开静态前端托管（单机一体/同域反代时启用；分域部署到 Cloudflare Pages 可设 LEDGER_SERVE_FRONTEND=0）
    index_html = frontend_dir / "index.html"
    if serve_frontend and index_html.exists():
        @app.get("/", include_in_schema=False)
        def public_frontend() -> FileResponse:
            return FileResponse(
                str(index_html),
                headers={"Cache-Control": "no-cache, must-revalidate"},
            )

        for asset_name in (
            "styles.css",
            "tour.css",
            "app.js",
            "tour.js",
            "config.js",
            "favicon.svg",
            "favicon.ico",
            "apple-touch-icon.png",
            "beian-mps.png",
        ):
            asset_file = frontend_dir / asset_name
            if asset_file.exists():
                def _make_handler(path_str: str):
                    def _serve() -> FileResponse:
                        return FileResponse(
                            path_str,
                            headers={"Cache-Control": "public, max-age=604800"},
                        )
                    return _serve

                app.add_api_route(
                    f"/{asset_name}",
                    _make_handler(str(asset_file)),
                    methods=["GET"],
                    include_in_schema=False,
                )

        data_dir = frontend_dir / "data"
        if data_dir.exists():
            app.mount("/data", StaticFiles(directory=str(data_dir)), name="frontend_data")
    else:
        @app.get("/", include_in_schema=False)
        def public_root() -> dict[str, str]:
            return {
                "service": "zhijiang-ledger-backend",
                "mode": "public_read_only" if not enable_admin else "local_admin",
                "health": "/api/v1/health",
            }

    return app


def __getattr__(name: str) -> FastAPI:
    if name == "public_app":
        inst = create_app(enable_admin=False)
        globals()[name] = inst
        return inst
    if name == "local_app":
        inst = create_app(enable_admin=True)
        globals()[name] = inst
        return inst
    if name == "app":
        inst = create_app()
        globals()[name] = inst
        return inst
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
