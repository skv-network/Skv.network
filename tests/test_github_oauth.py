"""Targeted tests for Fix #4: 1-Click GitHub OAuth ("Continue with GitHub")."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
APP_DIR = SRC / "app"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from app import api_keys as ak  # noqa: E402
from app import auth_funnel as af  # noqa: E402
from app import security as sec  # noqa: E402
from app import v7_auth  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_oauth_state():
    af.reset_rate_limits()
    af.reset_github_oauth_states()
    yield
    af.reset_rate_limits()
    af.reset_github_oauth_states()


def _init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    af.ensure_users_table(conn)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS user_api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            api_key TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT
        )"""
    )
    ak.ensure_schema(conn)
    conn.commit()
    return conn


def _make_oauth_client(db_path: Path, meta_dir: Path) -> TestClient:
    """Build a lightweight Starlette app wrapped in V7AuthMiddleware mirroring v7_account routes."""

    async def status_ep(request):
        return JSONResponse({"enabled": af.is_github_oauth_enabled()})

    async def start_ep(request):
        cfg = af.get_github_oauth_config()
        if not cfg["enabled"]:
            return JSONResponse({"detail": "GitHub OAuth is not enabled"}, status_code=503)
        state = af.create_github_oauth_state()
        auth_url = af.build_github_authorize_url(state, cfg=cfg)
        resp = RedirectResponse(url=auth_url, status_code=302)
        resp.set_cookie(
            key=af.GITHUB_OAUTH_COOKIE_NAME,
            value=state,
            max_age=af.GITHUB_OAUTH_STATE_TTL_SEC,
            httponly=True,
            samesite="lax",
            secure=True,
            path="/api/v7/auth/github",
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def callback_ep(request):
        code = request.query_params.get("code", "")
        state = request.query_params.get("state", "")
        error = request.query_params.get("error", "")
        cookie_state = request.cookies.get(af.GITHUB_OAUTH_COOKIE_NAME, "")
        conn = sqlite3.connect(str(db_path))
        try:
            result, err = af.complete_github_oauth_callback(
                conn,
                code=code,
                state=state,
                cookie_state=cookie_state,
                error=error,
                metadata_dir=str(meta_dir),
            )
        finally:
            conn.close()
        if err is not None:
            return JSONResponse(
                err.get("content") or {"detail": err["detail"]},
                status_code=err["status"],
            )
        resp = RedirectResponse(url=result["redirect_url"], status_code=302)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.delete_cookie(key=af.GITHUB_OAUTH_COOKIE_NAME, path="/api/v7/auth/github")
        return resp

    app = Starlette(
        routes=[
            Route("/api/v7/auth/github/status", status_ep, methods=["GET"]),
            Route("/api/v7/auth/github", start_ep, methods=["GET"]),
            Route("/api/v7/auth/github/callback", callback_ep, methods=["GET"]),
        ]
    )
    wrapped = v7_auth.V7AuthMiddleware(app)
    return TestClient(wrapped, base_url="https://skv.network")


def test_github_oauth_status_disabled_vs_enabled(monkeypatch, tmp_path):
    db_path = tmp_path / "shared.db"
    _init_db(db_path).close()
    client = _make_oauth_client(db_path, tmp_path / "meta")

    monkeypatch.delenv("SKV_GITHUB_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("SKV_GITHUB_OAUTH_CLIENT_SECRET", raising=False)
    r1 = client.get("/api/v7/auth/github/status")
    assert r1.status_code == 200
    assert r1.json() == {"enabled": False}

    # Only client_id without secret -> still disabled
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_ID", "gh_cid_123")
    r2 = client.get("/api/v7/auth/github/status")
    assert r2.status_code == 200
    assert r2.json() == {"enabled": False}

    # Both set -> enabled
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_SECRET", "gh_sec_456")
    r3 = client.get("/api/v7/auth/github/status")
    assert r3.status_code == 200
    assert r3.json() == {"enabled": True}


def test_github_oauth_start_redirect_and_cookie(monkeypatch, tmp_path):
    db_path = tmp_path / "shared.db"
    _init_db(db_path).close()
    client = _make_oauth_client(db_path, tmp_path / "meta")

    # Disabled -> 503
    monkeypatch.delenv("SKV_GITHUB_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("SKV_GITHUB_OAUTH_CLIENT_SECRET", raising=False)
    r_off = client.get("/api/v7/auth/github", follow_redirects=False)
    assert r_off.status_code == 503

    # Enabled -> 302 to GitHub authorize + secure HttpOnly SameSite=Lax cookie
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_ID", "gh_cid_test")
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_SECRET", "gh_sec_test")
    monkeypatch.delenv("SKV_GITHUB_OAUTH_REDIRECT_URI", raising=False)

    r = client.get("/api/v7/auth/github", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers.get("cache-control") == "no-store"

    loc = urlparse(r.headers["location"])
    assert loc.scheme == "https"
    assert loc.netloc == "github.com"
    assert loc.path == "/login/oauth/authorize"
    qs = parse_qs(loc.query)
    assert qs["client_id"] == ["gh_cid_test"]
    assert qs["redirect_uri"] == ["https://skv.network/api/v7/auth/github/callback"]
    assert qs["scope"] == ["read:user user:email"]
    state = qs["state"][0]
    assert len(state) >= 32

    set_cookie = r.headers.get("set-cookie", "")
    assert f"{af.GITHUB_OAUTH_COOKIE_NAME}={state}" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()
    assert "secure" in set_cookie.lower()


def test_github_oauth_callback_happy_path_new_user(monkeypatch, tmp_path):
    db_path = tmp_path / "shared.db"
    meta_dir = tmp_path / "meta"
    _init_db(db_path).close()
    client = _make_oauth_client(db_path, meta_dir)

    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_ID", "gh_cid_test")
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_SECRET", "gh_sec_test")
    monkeypatch.setattr(af, "exchange_github_code", lambda code, **kw: "gho_mock_token")
    monkeypatch.setattr(
        af,
        "fetch_github_user_and_emails",
        lambda token, **kw: (
            {"login": "octodev"},
            [
                {"email": "secondary@example.com", "verified": True, "primary": False},
                {"email": "OctoDev@Example.com", "verified": True, "primary": True},
            ],
        ),
    )

    r_start = client.get("/api/v7/auth/github", follow_redirects=False)
    state = parse_qs(urlparse(r_start.headers["location"]).query)["state"][0]

    r_cb = client.get(
        f"/api/v7/auth/github/callback?code=valid_code&state={state}",
        follow_redirects=False,
    )
    assert r_cb.status_code == 302
    assert r_cb.headers.get("cache-control") == "no-store"
    assert r_cb.headers.get("referrer-policy") == "no-referrer"

    loc = urlparse(r_cb.headers["location"])
    assert loc.path == "/profile"
    assert loc.query == "", "API key must NEVER appear in query string"
    frag = parse_qs(loc.fragment)
    assert frag["gh_email"] == ["octodev@example.com"]
    assert frag["gh_key"][0].startswith("sk_")
    assert frag["gh_agent_key"][0].startswith("sk_")
    assert frag["gh_url_token"][0].startswith("skurl_")

    # Verify DB state: user is confirmed with confirm_via='github_oauth'
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT email, confirmed, confirm_via FROM users WHERE email = ?",
            ("octodev@example.com",),
        ).fetchone()
        assert row == ("octodev@example.com", 1, "github_oauth")
        assert ak.user_for(frag["gh_key"][0], conn) == "octodev@example.com"
        assert ak.user_for(frag["gh_agent_key"][0], conn) == "octodev@example.com"
    finally:
        conn.close()


def test_github_oauth_callback_existing_confirmed_user(monkeypatch, tmp_path):
    db_path = tmp_path / "shared.db"
    meta_dir = tmp_path / "meta"
    conn = _init_db(db_path)
    orig_pw = sec.hash_password("UserPass123!")
    conn.execute(
        "INSERT INTO users (email, password_hash, confirmed, confirmation_code, confirm_via) "
        "VALUES (?, ?, 1, NULL, 'email')",
        ("existing@example.com", orig_pw),
    )
    orig_agent = ak.issue_named("existing@example.com", ak.PRIMARY_NAME, conn=conn)
    conn.commit()
    conn.close()

    client = _make_oauth_client(db_path, meta_dir)
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_ID", "gh_cid_test")
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_SECRET", "gh_sec_test")
    monkeypatch.setattr(af, "exchange_github_code", lambda code, **kw: "gho_existing")
    monkeypatch.setattr(
        af,
        "fetch_github_user_and_emails",
        lambda token, **kw: (
            {"login": "existing"},
            [{"email": "existing@example.com", "verified": True, "primary": True}],
        ),
    )

    r_start = client.get("/api/v7/auth/github", follow_redirects=False)
    state = parse_qs(urlparse(r_start.headers["location"]).query)["state"][0]
    r_cb = client.get(
        f"/api/v7/auth/github/callback?code=ok&state={state}",
        follow_redirects=False,
    )
    assert r_cb.status_code == 302
    loc = urlparse(r_cb.headers["location"])
    assert loc.query == ""
    frag = parse_qs(loc.fragment)
    assert frag["gh_email"] == ["existing@example.com"]
    assert frag["gh_key"][0].startswith("sk_")

    # Original password and original active agent key remain intact
    conn = sqlite3.connect(str(db_path))
    try:
        pw_hash = conn.execute(
            "SELECT password_hash FROM users WHERE email = ?", ("existing@example.com",)
        ).fetchone()[0]
        assert sec.verify_password("UserPass123!", pw_hash)
        assert ak.user_for(orig_agent["api_key"], conn) == "existing@example.com"
        assert ak.user_for(frag["gh_key"][0], conn) == "existing@example.com"
    finally:
        conn.close()


def test_github_oauth_callback_pre_hijack_protection(monkeypatch, tmp_path):
    """Unconfirmed account pre-registered by attacker must have password overwritten and old keys deactivated."""
    db_path = tmp_path / "shared.db"
    meta_dir = tmp_path / "meta"
    conn = _init_db(db_path)
    attacker_pw = "AttackerSecret999!"
    conn.execute(
        "INSERT INTO users (email, password_hash, confirmed, confirmation_code, confirm_via) "
        "VALUES (?, ?, 0, 'DEAD1234', 'email')",
        ("victim@example.com", sec.hash_password(attacker_pw)),
    )
    stale_key = ak.issue_named("victim@example.com", ak.PRIMARY_NAME, conn=conn)
    conn.commit()
    conn.close()

    client = _make_oauth_client(db_path, meta_dir)
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_ID", "gh_cid_test")
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_SECRET", "gh_sec_test")
    monkeypatch.setattr(af, "exchange_github_code", lambda code, **kw: "gho_victim")
    monkeypatch.setattr(
        af,
        "fetch_github_user_and_emails",
        lambda token, **kw: (
            {"login": "victim"},
            [{"email": "victim@example.com", "verified": True, "primary": True}],
        ),
    )

    r_start = client.get("/api/v7/auth/github", follow_redirects=False)
    state = parse_qs(urlparse(r_start.headers["location"]).query)["state"][0]
    r_cb = client.get(
        f"/api/v7/auth/github/callback?code=ok&state={state}",
        follow_redirects=False,
    )
    assert r_cb.status_code == 302
    frag = parse_qs(urlparse(r_cb.headers["location"]).fragment)
    assert frag["gh_email"] == ["victim@example.com"]
    assert frag["gh_key"][0].startswith("sk_")
    assert frag["gh_agent_key"][0].startswith("sk_")
    assert frag["gh_agent_key"][0] != stale_key["api_key"]

    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT password_hash, confirmed, confirmation_code, confirm_via FROM users WHERE email = ?",
            ("victim@example.com",),
        ).fetchone()
        assert row[1] == 1
        assert row[2] is None
        assert row[3] == "github_oauth"
        # Attacker password MUST fail login verification
        assert not sec.verify_password(attacker_pw, row[0])
        # Old pre-existing unconfirmed API key MUST be deactivated
        assert ak.user_for(stale_key["api_key"], conn) is None
        # Fresh keys work
        assert ak.user_for(frag["gh_key"][0], conn) == "victim@example.com"
        assert ak.user_for(frag["gh_agent_key"][0], conn) == "victim@example.com"
    finally:
        conn.close()


def test_github_oauth_csrf_state_invalid_missing_expired_replayed(monkeypatch, tmp_path):
    db_path = tmp_path / "shared.db"
    meta_dir = tmp_path / "meta"
    _init_db(db_path).close()
    client = _make_oauth_client(db_path, meta_dir)

    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_ID", "gh_cid_test")
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_SECRET", "gh_sec_test")
    monkeypatch.setattr(af, "exchange_github_code", lambda code, **kw: "gho_tok")
    monkeypatch.setattr(
        af,
        "fetch_github_user_and_emails",
        lambda token, **kw: (
            {"login": "user"},
            [{"email": "user@example.com", "verified": True, "primary": True}],
        ),
    )

    # 1. Missing state / code -> 400
    assert client.get("/api/v7/auth/github/callback?code=abc", follow_redirects=False).status_code == 400
    assert client.get("/api/v7/auth/github/callback?state=abc", follow_redirects=False).status_code == 400

    # 2. Mismatched cookie vs query state -> 400
    r_start = client.get("/api/v7/auth/github", follow_redirects=False)
    state = parse_qs(urlparse(r_start.headers["location"]).query)["state"][0]
    r_bad = client.get(
        "/api/v7/auth/github/callback?code=abc&state=wrong_state",
        follow_redirects=False,
    )
    assert r_bad.status_code == 400

    # 3. Missing cookie (fresh client without cookie) -> 400
    fresh_client = _make_oauth_client(db_path, meta_dir)
    r_nocookie = fresh_client.get(
        f"/api/v7/auth/github/callback?code=abc&state={state}",
        follow_redirects=False,
    )
    assert r_nocookie.status_code == 400

    # 4. First valid use succeeds, immediate replay with same state+cookie -> 400
    r_ok = client.get(
        f"/api/v7/auth/github/callback?code=abc&state={state}",
        follow_redirects=False,
    )
    assert r_ok.status_code == 302
    client.cookies.set(af.GITHUB_OAUTH_COOKIE_NAME, state, path="/api/v7/auth/github")
    r_replay = client.get(
        f"/api/v7/auth/github/callback?code=abc&state={state}",
        follow_redirects=False,
    )
    assert r_replay.status_code == 400

    # 5. Expired state -> rejected
    exp_state = af.create_github_oauth_state(now=1000.0, ttl_sec=600)
    ok, _ = af.consume_github_oauth_state(exp_state, exp_state, now=1601.0)
    assert ok is False


def test_github_oauth_callback_no_verified_email_rejected(monkeypatch, tmp_path):
    db_path = tmp_path / "shared.db"
    meta_dir = tmp_path / "meta"
    _init_db(db_path).close()
    client = _make_oauth_client(db_path, meta_dir)

    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_ID", "gh_cid_test")
    monkeypatch.setenv("SKV_GITHUB_OAUTH_CLIENT_SECRET", "gh_sec_test")
    monkeypatch.setattr(af, "exchange_github_code", lambda code, **kw: "gho_unverified")
    monkeypatch.setattr(
        af,
        "fetch_github_user_and_emails",
        lambda token, **kw: (
            {"login": "unverified", "email": "unverified@example.com"},
            [{"email": "unverified@example.com", "verified": False, "primary": True}],
        ),
    )

    r_start = client.get("/api/v7/auth/github", follow_redirects=False)
    state = parse_qs(urlparse(r_start.headers["location"]).query)["state"][0]
    r_cb = client.get(
        f"/api/v7/auth/github/callback?code=abc&state={state}",
        follow_redirects=False,
    )
    assert r_cb.status_code == 400
    assert "verified email" in r_cb.json()["detail"].lower()


def test_github_oauth_public_middleware_and_profile_ui():
    for ep in ("/auth/github/status", "/auth/github", "/auth/github/callback"):
        assert ep in v7_auth.PUBLIC_EXACT

    profile_html = (APP_DIR / "profile.html").read_text(encoding="utf-8")
    assert "Continue with GitHub" in profile_html
    assert "/api/v7/auth/github/status" in profile_html
    assert 'href="/api/v7/auth/github"' in profile_html
    assert "gh_key=" in profile_html
    assert "history.replaceState(null, '', '/profile')" in profile_html
