"""枝江记账本首次访问功能引导与使用帮助入口：静态资源托管与前端入口校验."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import create_app
from zhijiang_ledger.config import LedgerConfig, PROJECT_ROOT


def test_ledger_onboarding_tour_assets_served(tmp_path: Path) -> None:
    cfg = LedgerConfig(
        ledger_db_path=tmp_path / "ledger.db",
        corpus_db_path=tmp_path / "missing-corpus.db",
        enable_admin=False,
        meta={"members": [], "categories": []},
    )
    app = create_app(
        enable_admin=False,
        serve_frontend=True,
        anti_scrape=False,
        cfg=cfg,
    )
    client = TestClient(app)

    for path, expected_snippet in (
        ("/tour.css", ".zj-tour-spotlight"),
        ("/tour.js", "zj_ledger_tour_v1_done"),
    ):
        res = client.get(path)
        assert res.status_code == 200
        assert expected_snippet in res.text


def test_ledger_frontend_has_help_entries_and_tour_assets() -> None:
    html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    tour_js = (PROJECT_ROOT / "frontend" / "tour.js").read_text(encoding="utf-8")
    tour_css = (PROJECT_ROOT / "frontend" / "tour.css").read_text(encoding="utf-8")

    assert 'id="qaBtn"' in html
    assert 'id="helpTourBtn"' not in html
    assert 'id="qaReplayTourBtn"' in html
    assert 'id="footerHelpTourBtn"' in html
    assert "使用帮助" in html
    assert "重新看引导" in html
    assert "./tour.css" in html
    assert "./tour.js" in html

    assert "window.ZJTour" in tour_js
    assert "zj_ledger_tour_v1_done" in tour_js
    assert "#mobileTabBar" in tour_js
    assert "is-mobile-bottom" in tour_css
    assert "is-mobile-top" in tour_css
