"""记账本纠错 / 漏记引导：仅只读配置，无站内反馈写入接口."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import create_app
from zhijiang_ledger.config import LedgerConfig, PROJECT_ROOT, load_feedback_settings


def _write_config(path: Path, *, enabled: bool, uid: str = "396896138") -> None:
    path.write_text(
        json.dumps({"enableFeedback": enabled, "bilibiliUid": uid}, ensure_ascii=False),
        encoding="utf-8",
    )


def _configure(monkeypatch, config_path: Path) -> None:
    monkeypatch.setenv("LEDGER_FEEDBACK_CONFIG_PATH", str(config_path))
    monkeypatch.delenv("LEDGER_ENABLE_FEEDBACK", raising=False)
    monkeypatch.delenv("LEDGER_BILIBILI_UID", raising=False)


def test_feedback_config_is_hot_reloadable_and_env_override(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "feedback.json"
    _write_config(config_path, enabled=True, uid="12345")
    _configure(monkeypatch, config_path)
    assert load_feedback_settings() == {
        "enableFeedback": True,
        "bilibiliUid": "12345",
    }
    _write_config(config_path, enabled=False, uid="54321")
    assert load_feedback_settings() == {
        "enableFeedback": False,
        "bilibiliUid": "54321",
    }
    monkeypatch.setenv("LEDGER_ENABLE_FEEDBACK", "1")
    monkeypatch.setenv("LEDGER_BILIBILI_UID", "99999")
    assert load_feedback_settings() == {
        "enableFeedback": True,
        "bilibiliUid": "99999",
    }


def test_public_config_endpoint_has_no_feedback_write_route(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config_path = tmp_path / "feedback.json"
    _write_config(config_path, enabled=True, uid="396896138")
    _configure(monkeypatch, config_path)
    cfg = LedgerConfig(
        ledger_db_path=tmp_path / "ledger.db",
        corpus_db_path=tmp_path / "missing-corpus.db",
        enable_admin=False,
        meta={"members": [], "categories": []},
    )
    app = create_app(
        enable_admin=False,
        serve_frontend=False,
        anti_scrape=False,
        cfg=cfg,
    )
    client = TestClient(app)
    response = client.get("/api/v1/config")
    assert response.status_code == 200
    assert response.json() == {"enableFeedback": True, "bilibiliUid": "396896138"}
    assert response.headers.get("cache-control", "").startswith("no-store")

    # 明确断言：记账本公网 API 不存在任何反馈 POST 写入入口。
    feedback_write_routes = [
        route
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/") and "feedback" in getattr(route, "path", "")
    ]
    assert feedback_write_routes == []
    assert all("POST" not in getattr(route, "methods", set()) for route in app.routes if getattr(route, "path", "").startswith("/api/"))


def test_frontend_contains_guide_modal_and_no_new_feedback_input() -> None:
    html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    script = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    config_js = (PROJECT_ROOT / "frontend" / "config.js").read_text(encoding="utf-8")

    assert 'id="feedbackModal"' in html
    assert 'id="supplementFeedbackBtn"' in html
    assert "【记账本纠错】" in script
    assert "有错误？点这里纠正" in script
    assert '<button id="modalFeedbackBtn" class="modal-action-btn is-feedback hidden" type="button">有错误？点这里纠正</button>' in html
    assert "请前往B站私信发送，直达站长，感谢反馈~" in script
    assert "直接私信我即可补充漏记账目！" in script
    assert 'id="modalFeedbackBtn"' in html
    assert "modalFeedbackBtn" in script
    assert 'firm: "郑重承诺"' in script
    assert "mobile-strength-tag" in script
    assert "action-label-short" not in script
    assert "https://message.bilibili.com/#/whisper/mid" in script
    assert "https://space.bilibili.com/" in script
    assert "ENABLE_FEEDBACK" in config_js
    assert "BILIBILI_UID" in config_js
    # 引导弹窗只展示复制预览，不增加 textarea 或文本输入框。
    modal_start = html.index('id="feedbackModal"')
    modal_end = html.index("</div>\n  </div>", modal_start)
    modal_html = html[modal_start:modal_end]
    assert "<textarea" not in modal_html
    assert "<input" not in modal_html
