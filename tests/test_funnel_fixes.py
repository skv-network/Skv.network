"""Targeted tests for UX & conversion Fixes #1, #2, and #3."""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
APP_DIR = SRC / "app"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from app import auth_funnel as af  # noqa: E402
from app import site_config as sc  # noqa: E402
from app import v7_auth  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_rl():
    af.reset_rate_limits()
    yield
    af.reset_rate_limits()


# ---------------------------------------------------------------------------
# FIX #1: Landing / Trust / Navigation cleanup
# ---------------------------------------------------------------------------

def test_fix1_github_url_config_and_substitution(monkeypatch):
    monkeypatch.delenv("SKV_GITHUB_URL", raising=False)
    assert sc.get_github_url() == "https://github.com/skv-network/Skv.network"
    rendered = sc.render_site_html('<a href="__SKV_GITHUB_URL__">GitHub</a>')
    assert 'href="https://github.com/skv-network/Skv.network"' in rendered

    monkeypatch.setenv("SKV_GITHUB_URL", "https://github.com/skv-network/Skv.network")
    assert sc.get_github_url() == "https://github.com/skv-network/Skv.network"
    rendered2 = sc.render_site_html('<a href="__SKV_GITHUB_URL__">GitHub</a>')
    assert 'href="https://github.com/skv-network/Skv.network"' in rendered2


def test_fix1_home_ctas_nav_trust_strip_and_footer(monkeypatch):
    monkeypatch.delenv("SKV_GITHUB_URL", raising=False)
    html = sc.render_site_html((APP_DIR / "home.html").read_text(encoding="utf-8"))

    # Hero primary and secondary CTAs
    assert '<a href="/profile#signup" class="btn btn-purple">Get a Free Key</a>' in html
    assert '<a href="/connect" class="btn btn-gray">Quick Connect</a>' in html

    # Top nav has Get Free Key + GitHub, and does NOT have /guide
    nav_match = re.search(r'<nav aria-label="Main navigation">(.*?)</nav>', html, re.S)
    assert nav_match is not None
    nav_html = nav_match.group(1)
    assert 'href="/profile#signup"' in nav_html
    assert "Get Free Key" in nav_html
    assert "https://github.com/skv-network/Skv.network" in nav_html
    assert 'href="/guide"' not in nav_html

    # Footer has Agent Protocol / Guide + GitHub
    footer_match = re.search(r"<footer>(.*?)</footer>", html, re.S)
    assert footer_match is not None
    footer_html = footer_match.group(1)
    assert 'href="/guide">Agent Protocol / Guide</a>' in footer_html
    assert "https://github.com/skv-network/Skv.network" in footer_html

    # Trust strip under Hero CTA; no "Self-hostable" claim
    assert "Free · Open-Source (MIT) on" in html
    assert "Private by default · 1-click full ZIP export" in html
    assert "self-hostable" not in html.lower()


def test_fix1_github_links_in_key_templates(monkeypatch):
    monkeypatch.delenv("SKV_GITHUB_URL", raising=False)
    for name in ("home.html", "security.html", "support.html", "connect.html", "profile.html"):
        rendered = sc.render_site_html((APP_DIR / name).read_text(encoding="utf-8"))
        assert "https://github.com/skv-network/Skv.network" in rendered, f"Missing GitHub link in {name}"


def test_fix1_usdt_removed_from_all_pages_except_support():
    for path in sorted(APP_DIR.glob("*.html")):
        content = path.read_text(encoding="utf-8")
        if path.name == "support.html":
            assert "USDT TRON" in content
            assert "TKiRxHVxHSnZSP7ERwkv73nPmGfq2fKwJF" in content
        else:
            assert "USDT TRON" not in content, f"USDT TRON leaked in {path.name}"
            assert "TKiRxHVxHSnZSP7ERwkv73nPmGfq2fKwJF" not in content, f"USDT wallet leaked in {path.name}"


# ---------------------------------------------------------------------------
# FIX #2: Quick Connect Tabs inside /profile + Signup friction fixes
# ---------------------------------------------------------------------------

def test_fix2_profile_quick_connect_tabs_and_password_hint():
    html = (APP_DIR / "profile.html").read_text(encoding="utf-8")

    # Quick Connect card. Phone order puts Grok and ChatGPT first; Cursor stays.
    assert 'id="quick-connect-section"' in html
    for tab_label in ("Cursor", "Claude Code", "Grok", "ChatGPT", "OpenWebUI", "CLI"):
        assert f">{tab_label}</button>" in html
    assert 'id="btn-qc-copy"' in html
    assert "qcIsPhone" in html
    assert "data-qc-tab=\"grok\"" in html
    assert "The free ChatGPT phone app cannot add MCP" in html
    assert "Create URL token (one click)" in html
    assert "grok.com/connectors" in html
    assert "Memory entries becomes 1" in html
    assert 'id="stat-events-hint"' in html
    assert "The message may land in Spam" in html
    assert "Письмо может попасть в Спам" not in html
    assert 'id="reg-wait"' in html
    assert "Sending the confirmation email" in html
    assert "Отправляем письмо" not in html
    assert ">Copy to your AI</button>" in html
    assert "Скопируй своему ИИ" not in html
    assert "Select and copy manually" in html
    assert "sk_YOUR_KEY" not in html
    assert "skurl_YOUR_URL_TOKEN" not in html
    assert "pre-filled" not in html
    assert "Your full key is shown only once. Create a new key to fill this in." in html
    assert "Create a new key for this device" in html
    assert 'id="advanced-details"' in html
    assert ">Advanced</summary>" in html
    assert "Forgot password?" in html
    assert "function sendForgotLink" in html
    assert ">Replace key</button>" in html
    assert "memory line" in html
    assert "last used" in html
    assert "Memory entries 0 → 1" in html
    assert "CUBE" not in html
    assert "Help me connect SKV memory. Read https://skv.network/connect.txt and walk me through the steps." in html
    assert "https://skv.network/connect.txt" in html
    home = (APP_DIR / "home.html").read_text(encoding="utf-8")
    assert ">Copy to your AI</button>" in home
    assert "Скопируй своему ИИ" not in home
    assert "Select and copy manually" in home
    guide = (APP_DIR / "downloads" / "connect.txt").read_text(encoding="utf-8")
    for bit in (
        "Ask first",
        "Answer the human in their own language",
        "Memory entries",
        "grok.com/connectors",
        "free ChatGPT phone app cannot add MCP",
        "Create URL token (one click)",
        "The message may land in Spam",
        "https://skv.network/mcp/k/",
        "401",
    ):
        assert bit in guide, bit
    assert "Письмо может попасть в Спам" not in guide
    pages = (SRC / "app" / "routers" / "pages.py").read_text(encoding="utf-8")
    assert '@router.get("/connect.txt")' in pages
    assert '@router.get("/connect.md")' in pages
    llms = (APP_DIR / "downloads" / "llms.txt").read_text(encoding="utf-8")
    assert "https://skv.network/connect.txt" in llms

    # Password hint matches backend validation (min 6, no contradictory "At least 8")
    assert "At least 8 characters (min 6)" not in html
    assert 'minlength="6"' in html
    assert "At least 6 characters" in html

    # Resend verification email button + sessionStorage persistence
    assert 'id="btn-resend-confirm"' in html
    assert "/api/v7/auth/resend" in html
    assert "skv_pending_email" in html
    assert "verify_email" in html
    assert "verify_code" in html


def test_fix2_clickable_verification_email_payload():
    payload = af.build_confirmation_email_payload("alice+dev@example.com", "A1B2C3D4")
    assert payload["to"] == "alice+dev@example.com"
    assert "A1B2C3D4" in payload["text"]
    assert "A1B2C3D4" in payload["html"]
    assert "https://skv.network/profile?verify_email=alice%2Bdev%40example.com&verify_code=A1B2C3D4" in payload["text"]
    assert "https://skv.network/profile?verify_email=alice%2Bdev%40example.com&amp;verify_code=A1B2C3D4" in payload["html"]


def test_fix2_resend_confirmation_flow_and_rate_limit(tmp_path):
    db_path = tmp_path / "shared.db"
    conn = sqlite3.connect(str(db_path))
    try:
        af.ensure_users_table(conn)
        # Missing user -> not_found
        code, err, _ = af.prepare_resend_confirmation(conn, "missing@example.com", now=1000.0)
        assert code is None and err == "not_found"

        # Confirmed user -> already_confirmed
        conn.execute(
            "INSERT INTO users (email, password_hash, confirmed, confirmation_code) VALUES (?, 'h', 1, NULL)",
            ("done@example.com",),
        )
        conn.commit()
        code, err, _ = af.prepare_resend_confirmation(conn, "done@example.com", now=1000.0)
        assert code is None and err == "already_confirmed"

        # Unconfirmed user -> rotates code
        conn.execute(
            "INSERT INTO users (email, password_hash, confirmed, confirmation_code) VALUES (?, 'h', 0, 'OLD12345')",
            ("pending@example.com",),
        )
        conn.commit()
        code1, err1, retry1 = af.prepare_resend_confirmation(conn, "pending@example.com", now=1000.0)
        assert err1 is None and retry1 == 0 and code1 and len(code1) == 8
        stored = conn.execute("SELECT confirmation_code FROM users WHERE email=?", ("pending@example.com",)).fetchone()[0]
        assert stored == code1

        # Immediate retry within 60s -> rate_limited
        code2, err2, retry2 = af.prepare_resend_confirmation(conn, "pending@example.com", now=1010.0)
        assert code2 is None and err2 == "rate_limited" and retry2 >= 49

        # After 61s -> allowed again
        code3, err3, retry3 = af.prepare_resend_confirmation(conn, "pending@example.com", now=1061.0)
        assert err3 is None and retry3 == 0 and code3 and len(code3) == 8
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# FIX #3: Mobile-to-Desktop Bridge (1-click Magic Link + Save to Telegram)
# ---------------------------------------------------------------------------

def test_fix3_mobile_bridge_ui_and_telegram_button():
    expected_tg = (
        "https://t.me/share/url?url=https%3A%2F%2Fskv.network"
        "&text=SKV%20Network%20%E2%80%94%20shared%20MCP%20memory%20for%20Claude%2C%20Gemini%20%26%20Cursor"
    )
    for name in ("home.html", "connect.html"):
        html = (APP_DIR / name).read_text(encoding="utf-8")
        assert "On your phone? Send a 1-click setup link to your desktop" in html, f"Missing bridge in {name}"
        assert "/api/v7/auth/magic-link" in html, f"Missing magic-link endpoint in {name}"
        assert expected_tg in html, f"Missing Telegram share link in {name}"
        assert "Save link to Telegram" in html

    profile_html = (APP_DIR / "profile.html").read_text(encoding="utf-8")
    assert "/api/v7/auth/magic-verify" in profile_html
    assert "params.get('magic')" in profile_html

    # Middleware allowlist includes all new public auth endpoints
    for ep in ("/auth/resend", "/auth/magic-link", "/auth/magic-verify"):
        assert ep in v7_auth.PUBLIC_EXACT


def test_fix3_magic_link_creation_verify_single_use_and_expiry(tmp_path):
    db_path = tmp_path / "shared.db"
    meta_dir = tmp_path / "meta"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS user_api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            api_key TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT
        )"""
    )
    conn.commit()
    try:
        # 1. Create magic link for brand-new user
        ml = af.create_magic_link(conn, "mobile_new@example.com", ip="1.2.3.4", ttl_sec=600, now=2000.0)
        raw_tok = ml["token"]
        assert raw_tok.startswith("skm_")
        assert ml["expires_in"] == 600

        # Ensure plaintext token is NOT stored in SQLite (only SHA-256 hash)
        row = conn.execute("SELECT token_hash, email FROM magic_links").fetchone()
        assert row[0] != raw_tok
        assert len(row[0]) == 64
        assert row[1] == "mobile_new@example.com"

        # Magic link email payload contains clickable /profile?magic=... URL
        magic_url = af.build_magic_url(raw_tok)
        mail = af.build_magic_link_email_payload("mobile_new@example.com", magic_url)
        assert magic_url in mail["text"]
        assert magic_url in mail["html"]

        # 2. Verify creates account + issues sk_ + skurl_ + session key
        res, err = af.complete_magic_verify(conn, raw_tok, now=2050.0, metadata_dir=str(meta_dir))
        assert err is None
        assert res["status"] == "ok"
        assert res["is_new"] is True
        assert res["user_id"] == "mobile_new@example.com"
        assert res["api_key"].startswith("sk_")
        assert res["agent_key"].startswith("sk_")
        assert res["url_token"].startswith("skurl_")

        # 3. Single-use enforcement: reusing the same token fails with "used"
        res2, err2 = af.complete_magic_verify(conn, raw_tok, now=2060.0, metadata_dir=str(meta_dir))
        assert res2 is None
        assert err2["status"] == 400
        assert err2["error"] == "used"

        # 4. Second magic link for the now-existing confirmed user logs in (is_new=False)
        ml_existing = af.create_magic_link(conn, "mobile_new@example.com", ip="1.2.3.4", ttl_sec=600, now=2100.0)
        res3, err3 = af.complete_magic_verify(conn, ml_existing["token"], now=2110.0, metadata_dir=str(meta_dir))
        assert err3 is None
        assert res3["is_new"] is False
        assert res3["user_id"] == "mobile_new@example.com"
        assert res3["api_key"].startswith("sk_")

        # 5. Expired token fails with "expired"
        ml_exp = af.create_magic_link(conn, "late@example.com", ip="1.2.3.4", ttl_sec=60, now=3000.0)
        res4, err4 = af.complete_magic_verify(conn, ml_exp["token"], now=3061.0, metadata_dir=str(meta_dir))
        assert res4 is None
        assert err4["status"] == 400
        assert err4["error"] == "expired"

        # 6. Invalid token fails with "invalid"
        res5, err5 = af.complete_magic_verify(conn, "skm_nonexistent_token", now=3000.0, metadata_dir=str(meta_dir))
        assert res5 is None
        assert err5["status"] == 400
        assert err5["error"] == "invalid"
    finally:
        conn.close()


def test_fix3_magic_link_rate_limits():
    # Per-email cooldown (60s)
    ok1, _, _ = af.check_magic_rate_limit("u1@example.com", "10.0.0.1", now=5000.0)
    assert ok1 is True
    ok2, msg2, retry2 = af.check_magic_rate_limit("u1@example.com", "10.0.0.2", now=5010.0)
    assert ok2 is False and retry2 >= 49 and "Wait" in msg2

    # Per-IP limit (5 per 10 min) across different emails
    for i in range(2, 6):
        ok, _, _ = af.check_magic_rate_limit(f"u{i}@example.com", "10.0.0.1", now=5000.0 + i)
        assert ok is True
    ok6, msg6, retry6 = af.check_magic_rate_limit("u6@example.com", "10.0.0.1", now=5020.0)
    assert ok6 is False and retry6 > 0 and "Too many" in msg6


def test_digest_key_route_retries_000_and_alarms_only_on_a_real_status():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ops_evolver_funnel", ROOT / "ops" / "evolver.py")
    ev = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ev)
    calls = {"n": 0}

    def retry_then_401():
        calls["n"] += 1
        return "000" if calls["n"] == 1 else "401"

    assert ev._mcp_key_route_code(retry_then_401) == "401"
    assert calls["n"] == 2
    assert ev._mcp_key_route_alarm("401") is False
    assert ev._mcp_key_route_alarm("000") is False
    assert ev._mcp_key_route_alarm("") is False
    assert ev._mcp_key_route_alarm("200") is True
    calls["n"] = 0

    def still_down():
        calls["n"] += 1
        return "000"

    assert ev._mcp_key_route_code(still_down) == "000"
    assert calls["n"] == 2
    one = {"n": 0}

    def completed():
        one["n"] += 1
        return "500"

    assert ev._mcp_key_route_code(completed) == "500"
    assert one["n"] == 1


def test_b2_magic_link_overwrites_unconfirmed_attacker_password_and_deactivates_keys(tmp_path):
    from app.security import hash_password, verify_password
    from app import api_keys as ak

    db_path = tmp_path / "shared_b2.db"
    meta_dir = tmp_path / "meta_b2"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS user_api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            api_key TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT
        )"""
    )
    conn.commit()
    try:
        af.ensure_users_table(conn)
        ak.ensure_schema(conn)
        attacker_pw = "AttackerSecretPass123!"
        victim_email = "victim_prehijack@example.com"
        conn.execute(
            "INSERT INTO users (email, password_hash, confirmed, confirmation_code) VALUES (?, ?, 0, 'deadbeef')",
            (victim_email, hash_password(attacker_pw)),
        )
        # Pre-existing unconfirmed API key (if any) must be deactivated on magic-link confirm
        pre_key = ak.issue_named(victim_email, ak.PRIMARY_NAME, conn=conn)
        conn.commit()
        assert ak.user_for(pre_key["api_key"], conn=conn) == victim_email

        ml = af.create_magic_link(conn, victim_email, ip="2.3.4.5", ttl_sec=600, now=6000.0)
        res, err = af.complete_magic_verify(conn, ml["token"], now=6010.0, metadata_dir=str(meta_dir))
        assert err is None
        assert res["status"] == "ok"
        assert res["is_new"] is True

        # Attacker password MUST NOT verify anymore
        stored_hash, confirmed = conn.execute(
            "SELECT password_hash, confirmed FROM users WHERE email = ?", (victim_email,)
        ).fetchone()
        assert confirmed == 1
        assert verify_password(attacker_pw, stored_hash) is False

        # Pre-existing key must be deactivated; newly issued keys must work
        assert ak.user_for(pre_key["api_key"], conn=conn) is None
        assert ak.user_for(res["agent_key"], conn=conn) == victim_email
        assert ak.user_for(res["api_key"], conn=conn) == victim_email
    finally:
        conn.close()


def test_b4_privacy_and_all_rendered_pages_have_no_github_placeholder():
    from pathlib import Path
    from app.site_config import render_site_html

    root = Path(__file__).resolve().parents[1]
    app_dir = root / "src" / "app"

    # /privacy route in main.py must pass privacy.html through render_site_html
    main_src = (app_dir / "main.py").read_text(encoding="utf-8")
    privacy_block = main_src.split('@app.get("/privacy")', 1)[1].split("@app.get(", 1)[0]
    assert "render_site_html" in privacy_block

    # /profile route in pages.py must set Referrer-Policy: no-referrer
    pages_src = (app_dir / "routers" / "pages.py").read_text(encoding="utf-8")
    profile_block = pages_src.split('@router.get("/profile")', 1)[1].split("@router.get(", 1)[0]
    assert "Referrer-Policy" in profile_block and "no-referrer" in profile_block

    # Every HTML template in src/app/ (including privacy.html) rendered through render_site_html
    html_files = sorted(app_dir.glob("*.html"))
    assert any(hf.name == "privacy.html" for hf in html_files)
    assert len(html_files) >= 10
    for hf in html_files:
        rendered = render_site_html(hf.read_text(encoding="utf-8"))
        assert "__SKV_GITHUB_URL__" not in rendered, f"Literal placeholder remained in {hf.name}"


def test_magic_ip_hits_bounded_cleanup():
    old_hits = dict(af._MAGIC_IP_HITS)
    try:
        af._MAGIC_IP_HITS.clear()
        for i in range(5005):
            af._MAGIC_IP_HITS[f"198.51.100.{i}"] = [100.0]
        ok, _, _ = af.check_magic_rate_limit("clean@example.com", "203.0.113.1", now=10000.0)
        assert ok is True
        assert len(af._MAGIC_IP_HITS) < 50
    finally:
        af._MAGIC_IP_HITS.clear()
        af._MAGIC_IP_HITS.update(old_hits)
