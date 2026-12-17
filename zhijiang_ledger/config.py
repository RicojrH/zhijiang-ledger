"""项目配置加载与成员/品类常量定义."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORPUS_DB = Path(r"E:\antigravity\枝江数据库\data\zhijiang_subtitles.db")

VALID_CATEGORIES = (
    "song",
    "dance",
    "stream_plan",
    "other",
)

# 兼容旧分类值，自动归并到 4 大核心品类
CATEGORY_ALIAS_MAP = {
    "game": "other",
    "cos_outfit": "other",
    "gift_benefit": "other",
}

VALID_STATUSES = (
    "pending_review",
    "owed",
    "in_progress",
    "fulfilled",
    "partial",
    "cancelled",
    "rejected",
)

PUBLIC_STATUSES = ("owed", "in_progress", "fulfilled", "partial", "cancelled")

VALID_PROMISE_STRENGTHS = ("firm", "casual", "tease")
VALID_MENTION_TYPES = ("origin", "remind", "progress")
VALID_FULFILL_TYPES = ("official_video", "live_replay", "clip", "post")
_FEEDBACK_UID_RE = re.compile(r"^\d{1,20}$")
_DEFAULT_BILIBILI_UID = "396896138"


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def load_feedback_settings(env_prefix: str = "LEDGER") -> Dict[str, Any]:
    """实时读取反馈引导配置（不涉及任何站内反馈提交或写入）."""
    path_raw = os.getenv(f"{env_prefix}_FEEDBACK_CONFIG_PATH", "").strip()
    config_path = Path(path_raw) if path_raw else (PROJECT_ROOT / "config" / "feedback.json")
    if not config_path.is_absolute():
        config_path = PROJECT_ROOT / config_path

    file_data: Dict[str, Any] = {}
    try:
        parsed = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            file_data = parsed
    except (OSError, ValueError, TypeError):
        pass

    raw_enabled = file_data.get("enableFeedback", True)
    if isinstance(raw_enabled, bool):
        enabled_default = raw_enabled
    else:
        enabled_default = str(raw_enabled).strip().lower() in ("1", "true", "yes", "on")

    file_uid = str(file_data.get("bilibiliUid", _DEFAULT_BILIBILI_UID)).strip()
    if not _FEEDBACK_UID_RE.fullmatch(file_uid):
        file_uid = _DEFAULT_BILIBILI_UID
    env_uid = os.getenv(f"{env_prefix}_BILIBILI_UID", "").strip()
    uid = env_uid if _FEEDBACK_UID_RE.fullmatch(env_uid) else file_uid

    return {
        "enableFeedback": _env_bool(f"{env_prefix}_ENABLE_FEEDBACK", enabled_default),
        "bilibiliUid": uid,
    }


@dataclass
class LedgerConfig:
    project_root: Path = PROJECT_ROOT
    corpus_db_path: Path = DEFAULT_CORPUS_DB
    ledger_db_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "ledger.db")
    exports_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "exports" / "gemini_batches")
    imports_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "imports" / "gemini_outputs")
    host: str = "127.0.0.1"
    port: int = 8010
    enable_admin: bool = True
    cors_origins: List[str] = field(default_factory=lambda: ["*"])
    feedback_url: str = ""
    llm_api_key: str = ""
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_model: str = "deepseek-chat"
    meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def members(self) -> List[Dict[str, Any]]:
        return list(self.meta.get("members", []))

    @property
    def member_names(self) -> List[str]:
        return [m["name"] for m in self.members]

    @property
    def alias_to_member(self) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        for m in self.members:
            canon = m["name"]
            mapping[canon.lower()] = canon
            for a in m.get("aliases", []):
                mapping[str(a).strip().lower()] = canon
        return mapping


def load_config(env_path: Path | None = None) -> LedgerConfig:
    _load_dotenv(env_path or (PROJECT_ROOT / ".env"))

    corpus_raw = os.getenv("LEDGER_CORPUS_DB_PATH", str(DEFAULT_CORPUS_DB)).strip()
    corpus_path = Path(corpus_raw) if corpus_raw else DEFAULT_CORPUS_DB
    if not corpus_path.is_absolute():
        corpus_path = (PROJECT_ROOT / corpus_path).resolve()

    ledger_raw = os.getenv("LEDGER_DB_PATH", "data/ledger.db").strip()
    ledger_path = Path(ledger_raw)
    if not ledger_path.is_absolute():
        ledger_path = (PROJECT_ROOT / ledger_path).resolve()

    meta_path = PROJECT_ROOT / "config" / "members.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}

    cors_raw = os.getenv("LEDGER_CORS_ORIGINS", "*").strip()
    cors_origins = [x.strip() for x in cors_raw.split(",") if x.strip()] or ["*"]

    return LedgerConfig(
        project_root=PROJECT_ROOT,
        corpus_db_path=corpus_path,
        ledger_db_path=ledger_path,
        exports_dir=PROJECT_ROOT / "exports" / "gemini_batches",
        imports_dir=PROJECT_ROOT / "imports" / "gemini_outputs",
        host=os.getenv("LEDGER_HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=int(os.getenv("LEDGER_PORT", "8010").strip() or "8010"),
        enable_admin=os.getenv("LEDGER_ENABLE_ADMIN", "1").strip().lower() not in ("0", "false", "no"),
        cors_origins=cors_origins,
        feedback_url=os.getenv("LEDGER_FEEDBACK_URL", "").strip(),
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        llm_base_url=os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1").strip() or "https://api.deepseek.com/v1",
        llm_model=os.getenv("LLM_MODEL", "deepseek-chat").strip() or "deepseek-chat",
        meta=meta,
    )
