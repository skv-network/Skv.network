"""Tests for server-side conversion funnel metrics and tablet header breakpoint."""
from __future__ import annotations

import importlib
import importlib.util
import os
import re
import sqlite3
import sys
import types
from datetime import datetime, timezone

import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request as StarletteRequest
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app import funnel_metrics as fm


@pytest.fixture(autouse=True)
def _clean_funnel_caches():
    fm._reset_caches()
    yield
    fm._reset_caches()


def _load_pages_module(monkeypatch):
    """Import app.routers.pages using Starlette shim when FastAPI is not installed."""
    if "fastapi" not in sys.modules:
        try:
            import fastapi  # noqa: F401
        except ModuleNotFoundError:
            fa = types.ModuleType("fastapi")

            class _ShimRouter:
                def get(self, path, **kw):
                    return lambda fn: fn

                def post(self, path, **kw):
                    return lambda fn: fn

                def delete(self, path, **kw):
                    return lambda fn: fn

            fa.APIRouter = _ShimRouter
            fa.HTTPException = StarletteHTTPException
            fa.Request = StarletteRequest

            fa_resp = types.ModuleType("fastapi.responses")
            fa_resp.HTMLResponse = HTMLResponse
            fa_resp.FileResponse = FileResponse
            fa_resp.RedirectResponse = RedirectResponse
            fa_resp.JSONResponse = JSONResponse

            monkeypatch.setitem(sys.modules, "fastapi", fa)
            monkeypatch.setitem(sys.modules, "fastapi.responses", fa_resp)
            monkeypatch.delitem(sys.modules, "app.routers.pages", raising=False)
    return importlib.import_module("app.routers.pages")


def test_record_and_summary_math(tmp_path, monkeypatch):
    db = str(tmp_path / "funnel.db")
    monkeypatch.setenv("SKV_FUNNEL_DB", db)

    d1 = "2026-12-20"
    d2 = "2026-12-21"
    for _ in range(10):
        assert fm.record("landing_view", day=d1) is True
    for _ in range(4):
        assert fm.record("oauth_github_start", day=d1) is True
    for _ in range(2):
        assert fm.record("oauth_github_complete", day=d1) is True
    assert fm.record("signup_complete", day=d1) is True
    assert fm.record("signup_complete", day=d2) is True
    assert fm.record("magic_link_request", day=d2) is True
    assert fm.record("first_mcp_turn", day=d2) is True

    # Unknown event must be ignored
    assert fm.record("not_a_real_event", day=d2) is False
    assert fm.record("", day=d2) is False

    rep = fm.summary(days=2, today=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc))
    assert rep["dates"] == [d1, d2]
    assert rep["by_day"][d1]["landing_view"] == 10
    assert rep["by_day"][d1]["oauth_github_start"] == 4
    assert rep["by_day"][d2]["signup_complete"] == 1
    assert rep["totals"]["landing_view"] == 10
    assert rep["totals"]["oauth_github_start"] == 4
    assert rep["totals"]["oauth_github_complete"] == 2
    assert rep["totals"]["magic_link_request"] == 1
    assert rep["totals"]["signup_complete"] == 2
    assert rep["totals"]["first_mcp_turn"] == 1
    assert "not_a_real_event" not in rep["totals"]

    conv = rep["conversions"]
    assert conv["oauth_github_start_per_landing"] == pytest.approx(0.4)
    assert conv["oauth_github_complete_per_start"] == pytest.approx(0.5)
    assert conv["magic_link_per_landing"] == pytest.approx(0.1)
    assert conv["signup_per_landing"] == pytest.approx(0.2)
    assert conv["first_mcp_turn_per_signup"] == pytest.approx(0.5)


def test_summary_safe_division_empty_db(tmp_path, monkeypatch):
    db = str(tmp_path / "does_not_exist.db")
    monkeypatch.setenv("SKV_FUNNEL_DB", db)

    rep = fm.summary(days=7, read_only=True)
    # Read-only summary must not create a missing DB file
    assert not os.path.exists(db)
    assert all(v == 0 for v in rep["totals"].values())
    assert all(v == 0.0 for v in rep["conversions"].values())


def test_record_mcp_turn_dedup_and_zero_pii(tmp_path, monkeypatch):
    db = str(tmp_path / "funnel.db")
    monkeypatch.setenv("SKV_FUNNEL_DB", db)

    user_email = "alice.secret@example.com"
    assert fm.record_mcp_turn(user_email, day="2026-12-21") is True
    # Second turn (cached)
    assert fm.record_mcp_turn(user_email, day="2026-12-21") is False
    # Second turn after cache reset (deduped by SQLite table)
    fm._reset_caches()
    assert fm.record_mcp_turn(user_email, day="2026-12-21") is False
    # Different user counts once
    assert fm.record_mcp_turn("bob@example.com", day="2026-12-21") is True
    # Blank / unknown user ignored
    assert fm.record_mcp_turn("", day="2026-12-21") is False
    assert fm.record_mcp_turn("?", day="2026-12-21") is False

    rep = fm.summary(days=1, today=datetime(2026, 12, 21, tzinfo=timezone.utc))
    assert rep["totals"]["first_mcp_turn"] == 2

    # Verify zero PII in SQLite tables
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT user_hash FROM funnel_mcp_users").fetchall()
        assert len(rows) == 2
        for (h,) in rows:
            assert "alice" not in h
            assert "bob" not in h
            assert "@" not in h
            assert len(h) == 32
    finally:
        conn.close()


def test_pages_record_and_survive_unwritable_storage(tmp_path, monkeypatch):
    pages_mod = _load_pages_module(monkeypatch)

    async def _home(request):
        return await pages_mod.home()

    async def _guide(request):
        return await pages_mod.guide_page()

    async def _profile(request):
        return await pages_mod.profile_page()

    app = Starlette(
        routes=[
            Route("/", _home),
            Route("/guide", _guide),
            Route("/profile", _profile),
        ]
    )
    client = TestClient(app)

    # 1. Normal temp DB records views
    db = str(tmp_path / "pages_funnel.db")
    monkeypatch.setenv("SKV_FUNNEL_DB", db)
    assert client.get("/").status_code == 200
    assert client.get("/guide").status_code == 200
    assert client.get("/profile").status_code == 200

    rep = fm.summary(days=1)
    assert rep["totals"]["landing_view"] == 1
    assert rep["totals"]["guide_view"] == 1
    assert rep["totals"]["profile_view"] == 1

    # 2. Point SKV_FUNNEL_DB at a directory (unwritable as SQLite file) -> pages still return 200
    bad_dir = str(tmp_path / "unwritable_dir")
    os.makedirs(bad_dir, exist_ok=True)
    monkeypatch.setenv("SKV_FUNNEL_DB", bad_dir)
    fm._reset_caches()

    assert fm.record("landing_view") is False
    r_home = client.get("/")
    r_guide = client.get("/guide")
    r_prof = client.get("/profile")
    assert r_home.status_code == 200 and "SKV" in r_home.text
    assert r_guide.status_code == 200 and "SKV" in r_guide.text
    assert r_prof.status_code == 200 and "SKV" in r_prof.text


def test_admin_funnel_endpoint_wired_owner_only():
    v7_acc_path = os.path.join(
        os.path.dirname(__file__), "..", "src", "app", "routers", "v7_account.py"
    )
    src = open(v7_acc_path, encoding="utf-8").read()
    m = re.search(r'@router\.get\("/admin/funnel"\)(.*?)return _fm\.summary', src, re.S)
    assert m, "GET /admin/funnel endpoint not found in v7_account.py"
    body = m.group(1)
    assert "_is_owner(_request_user(request))" in body
    assert "status_code=403" in body


def test_ops_funnel_stats_cli(tmp_path, capsys):
    db = str(tmp_path / "cli_funnel.db")
    fm.record("landing_view", db=db)
    fm.record("signup_complete", db=db)

    spec = importlib.util.spec_from_file_location(
        "funnel_stats_cli",
        os.path.join(os.path.dirname(__file__), "..", "ops", "funnel_stats.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    rc = mod.main(["--days", "3", "--db", db])
    assert rc == 0
    out = capsys.readouterr().out
    assert "SKV Funnel Stats (last 3 UTC days)" in out
    assert "TOTAL" in out
    assert "Conversions:" in out


def test_tablet_header_breakpoint_900px():
    app_dir = os.path.join(os.path.dirname(__file__), "..", "src", "app")
    pages = [
        "home.html", "about.html", "connect.html", "features.html",
        "guide.html", "integrations.html", "privacy.html", "profile.html",
        "security.html", "support.html", "trials.html",
    ]
    pat = re.compile(r"@media\s*\(\s*max-width\s*:\s*900px\s*\)\s*\{[^}]*nav\s*\{\s*display\s*:\s*none", re.S)
    for name in pages:
        html = open(os.path.join(app_dir, name), encoding="utf-8").read()
        assert pat.search(html), f"{name} missing 900px nav hide breakpoint"
