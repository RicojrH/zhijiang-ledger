"""站点公告读写与规范化工具（config/announcements.json）."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List


def resolve_announcements_path(project_root: Path) -> Path:
    env_path = os.getenv("LEDGER_ANNOUNCEMENTS_PATH", "").strip()
    return Path(env_path) if env_path else (project_root / "config" / "announcements.json")


ALLOWED_ANNOUNCEMENT_LEVELS = ("info", "change", "warn", "danger", "purple", "pink", "teal", "gray")


def _normalize_item(item: Dict[str, Any]) -> Dict[str, Any]:
    level = str(item.get("level", "info")).strip().lower()
    if level not in ALLOWED_ANNOUNCEMENT_LEVELS:
        level = "info"
    return {
        "id": str(item.get("id", "")).strip(),
        "tag": str(item.get("tag", "公告")).strip() or "公告",
        "level": level,
        "date": str(item.get("date", "")).strip(),
        "pinned": bool(item.get("pinned", False)),
        "active": item.get("active", True) is not False,
        "content": str(item.get("content", "")).strip(),
    }


def load_announcements(project_root: Path, *, include_inactive: bool = False) -> List[Dict[str, Any]]:
    """实时读取 config/announcements.json 中的公告，改文件即刻生效无需重启服务."""
    path = resolve_announcements_path(project_root)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []

    raw_items = raw.get("items", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    result: List[Dict[str, Any]] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        norm = _normalize_item(raw_item)
        if not include_inactive and (not norm["active"] or not norm["content"]):
            continue
        result.append(norm)

    if include_inactive:
        return result

    pinned = sorted([x for x in result if x["pinned"]], key=lambda x: x["date"], reverse=True)
    normal = sorted([x for x in result if not x["pinned"]], key=lambda x: x["date"], reverse=True)
    return pinned + normal


def save_announcements(project_root: Path, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """保存公告列表到 config/announcements.json."""
    path = resolve_announcements_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized: List[Dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        norm = _normalize_item(item)
        if not norm["content"]:
            continue
        if not norm["id"]:
            norm["id"] = f"{norm['date'] or 'ann'}-{idx + 1}"
        normalized.append(norm)

    path.write_text(json.dumps({"items": normalized}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return normalized
