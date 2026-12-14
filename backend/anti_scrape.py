"""公网只读模式反爬虫、UA 过滤与轻量滑动窗口限流中间件（对齐《枝江数据库》架构）."""

from __future__ import annotations

import os
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Deque, Dict, Optional

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

ROBOTS_TXT_CONTENT = (
    "User-agent: *\n"
    "Disallow: /api/\n"
    "Disallow: /admin\n"
    "Disallow: /debug\n"
)

_BLOCKED_UA_SUBSTRINGS = (
    "scrapy",
    "python-requests",
    "python-urllib",
    "aiohttp",
    "curl/",
    "wget/",
    "httpclient",
    "go-http-client",
    "headlesschrome",
    "playwright",
    "puppeteer",
)


def extract_client_ip(request: Request) -> str:
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",")[0].strip()
    xri = (request.headers.get("x-real-ip") or "").strip()
    if xri:
        return xri
    return (request.client.host if request.client else "unknown") or "unknown"


@dataclass
class AntiScrapeConfig:
    enabled: bool = False
    block_bad_ua: bool = True
    per_min_limit: int = 120
    per_hour_limit: int = 2000

    @classmethod
    def from_env(cls, *, default_enabled: bool = False, enabled_override: Optional[bool] = None) -> "AntiScrapeConfig":
        if enabled_override is not None:
            en = enabled_override
        else:
            raw = os.getenv("LEDGER_ANTI_SCRAPE", "").strip().lower()
            en = default_enabled if not raw else raw not in ("0", "false", "no", "off")
        return cls(
            enabled=en,
            block_bad_ua=os.getenv("LEDGER_BLOCK_SCRAPER_UA", "1").strip().lower() not in ("0", "false", "no"),
            per_min_limit=int(os.getenv("LEDGER_RL_PER_MIN", "120") or "120"),
            per_hour_limit=int(os.getenv("LEDGER_RL_PER_HOUR", "2000") or "2000"),
        )


class AntiScrapeMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, config: AntiScrapeConfig) -> None:
        super().__init__(app)
        self.cfg = config
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)

    async def dispatch(self, request: Request, call_next):
        if not self.cfg.enabled or not request.url.path.startswith("/api/"):
            return await call_next(request)

        ua = (request.headers.get("user-agent") or "").strip().lower()
        if self.cfg.block_bad_ua and (not ua or any(b in ua for b in _BLOCKED_UA_SUBSTRINGS)):
            return JSONResponse(status_code=403, content={"detail": "Forbidden"})

        ip = extract_client_ip(request)
        now = time.monotonic()
        dq = self._hits[ip]
        while dq and now - dq[0] > 3600.0:
            dq.popleft()

        recent_min = sum(1 for ts in dq if now - ts <= 60.0)
        if recent_min >= self.cfg.per_min_limit or len(dq) >= self.cfg.per_hour_limit:
            return JSONResponse(
                status_code=429,
                content={"detail": "请求过于频繁，请稍后再试"},
                headers={"Retry-After": "30"},
            )
        dq.append(now)
        return await call_next(request)
