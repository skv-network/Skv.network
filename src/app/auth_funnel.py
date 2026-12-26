"""Conversion funnel auth helpers: clickable verify emails, resend cooldown, and 1-click Magic Links.

Pure-Python module (no FastAPI import at top level) so it can be unit-tested
directly in lightweight venvs as well as wired into FastAPI routers.
"""
from __future__ import annotations

import hashlib
import html as _html
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from urllib.parse import urlencode

DEFAULT_BASE_URL = "https://skv.network"
DEFAULT_MAGIC_TTL_SEC = 1800  # 30 minutes
MAGIC_EMAIL_COOLDOWN_SEC = 60
MAGIC_IP_LIMIT = 5
MAGIC_IP_WINDOW_SEC = 600  # 10 minutes
RESEND_COOLDOWN_SEC = 60

DEFAULT_GITHUB_REDIRECT_URI = "https://skv.network/api/v7/auth/github/callback"
GITHUB_OAUTH_STATE_TTL_SEC = 600  # 10 minutes
GITHUB_OAUTH_COOKIE_NAME = "skv_gh_oauth_state"

_EMAIL_RX = re.compile(r"^[^@\s<>\"']{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")

_RL_LOCK = threading.Lock()
_MAGIC_EMAIL_LAST: dict[str, float] = {}
_MAGIC_IP_HITS: dict[str, list[float]] = defaultdict(list)
_RESEND_EMAIL_LAST: dict[str, float] = {}

_GH_STATE_LOCK = threading.Lock()
_GH_OAUTH_STATES: dict[str, float] = {}


def get_base_url() -> str:
    return (os.environ.get("SKV_PUBLIC_BASE_URL") or "").strip().rstrip("/") or DEFAULT_BASE_URL


def get_magic_ttl_sec() -> int:
    raw = (os.environ.get("SKV_MAGIC_LINK_TTL_SEC") or "").strip()
    if not raw:
        return DEFAULT_MAGIC_TTL_SEC
    try:
        val = int(raw)
        return val if 60 <= val <= 86400 else DEFAULT_MAGIC_TTL_SEC
    except ValueError:
        return DEFAULT_MAGIC_TTL_SEC


def is_valid_email(email: str) -> bool:
    s = (email or "").strip()
    return bool(s and len(s) <= 254 and _EMAIL_RX.match(s))


def build_verify_url(email: str, code: str, base_url: str | None = None) -> str:
    base = (base_url or get_base_url()).rstrip("/")
    qs = urlencode({"verify_email": email, "verify_code": code})
    return f"{base}/profile?{qs}"


def build_magic_url(token: str, base_url: str | None = None) -> str:
    base = (base_url or get_base_url()).rstrip("/")
    qs = urlencode({"magic": token})
    return f"{base}/profile?{qs}"


def build_confirmation_email_payload(email: str, code: str, base_url: str | None = None) -> dict:
    """Build Resend email payload with BOTH a 1-click verification link and the 8-char code."""
    verify_url = build_verify_url(email, code, base_url=base_url)
    esc_url = _html.escape(verify_url, quote=True)
    esc_code = _html.escape(code)
    text = (
        f"Confirm your SKV Network account in 1 click:\n"
        f"{verify_url}\n\n"
        f"Or enter this confirmation code on the registration page: {code}\n"
    )
    html_body = (
        "<div style=\"font-family:Inter,-apple-system,Segoe UI,Roboto,sans-serif;max-width:520px;margin:0 auto;color:#111827;\">"
        "<h2 style=\"margin:0 0 12px;\">Confirm your SKV Network account</h2>"
        "<p style=\"margin:0 0 16px;\">Click the button below to verify your email and get your ready-to-paste Quick Connect keys:</p>"
        f"<p style=\"margin:0 0 20px;\"><a href=\"{esc_url}\" style=\"display:inline-block;background:#7c3aed;color:#ffffff;text-decoration:none;padding:12px 20px;border-radius:8px;font-weight:600;\">Verify Email &amp; Open Quick Connect</a></p>"
        f"<p style=\"margin:0 0 8px;font-size:13px;color:#4b5563;\">Or enter this 8-character code manually: <strong style=\"font-family:monospace;font-size:15px;color:#111827;\">{esc_code}</strong></p>"
        f"<p style=\"margin:16px 0 0;font-size:12px;color:#6b7280;word-break:break-all;\">Direct link: <a href=\"{esc_url}\">{esc_url}</a></p>"
        "</div>"
    )
    return {
        "from": "SKV Network <noreply@skv.network>",
        "to": email,
        "subject": "SKV Network — Confirm your email",
        "text": text,
        "html": html_body,
    }


def build_magic_link_email_payload(email: str, magic_url: str, ttl_minutes: int = 30) -> dict:
    """Build Resend email payload for the 1-click desktop Magic Link."""
    esc_url = _html.escape(magic_url, quote=True)
    text = (
        "Open this 1-click setup link on your desktop to sign in to SKV Network "
        "and copy your Cursor / Claude Code / ChatGPT / OpenWebUI / CLI config:\n\n"
        f"{magic_url}\n\n"
        f"This single-use link expires in {ttl_minutes} minutes.\n"
        "If you did not request it, you can safely ignore this email."
    )
    html_body = (
        "<div style=\"font-family:Inter,-apple-system,Segoe UI,Roboto,sans-serif;max-width:520px;margin:0 auto;color:#111827;\">"
        "<h2 style=\"margin:0 0 12px;\">Your 1-click SKV Network desktop setup link</h2>"
        "<p style=\"margin:0 0 16px;\">Open this button on your laptop or desktop to sign in immediately and grab your copy-ready MCP config for Cursor, Claude Code, ChatGPT, OpenWebUI, or CLI:</p>"
        f"<p style=\"margin:0 0 20px;\"><a href=\"{esc_url}\" style=\"display:inline-block;background:#7c3aed;color:#ffffff;text-decoration:none;padding:12px 20px;border-radius:8px;font-weight:600;\">Open Quick Connect on Desktop</a></p>"
        f"<p style=\"margin:0 0 8px;font-size:13px;color:#4b5563;\">Single-use link · expires in {ttl_minutes} minutes.</p>"
        f"<p style=\"margin:12px 0 0;font-size:12px;color:#6b7280;word-break:break-all;\">Direct link: <a href=\"{esc_url}\">{esc_url}</a></p>"
        "</div>"
    )
    return {
        "from": "SKV Network <noreply@skv.network>",
        "to": email,
        "subject": "SKV Network — Your 1-click desktop setup link",
        "text": text,
        "html": html_body,
    }


def send_magic_link_email(email: str, magic_url: str, ttl_sec: int | None = None) -> bool:
    """Send 1-click Magic Link email via existing Resend mailer."""
    try:
        from app.security import get_resend_api_key, resend_post
        if not get_resend_api_key():
            print(f"[SKV] magic-link mail skipped, no key, for {email}")
            return False
        ttl_min = max(1, int((ttl_sec or get_magic_ttl_sec()) // 60))
        payload = build_magic_link_email_payload(email, magic_url, ttl_minutes=ttl_min)
        resp = resend_post(payload, user_agent="skv-magic", timeout=25)
        if resp.status_code == 200:
            print(f"[SKV] Magic link sent to {email}: {resp.json().get('id', 'ok')}")
            return True
        print(f"[SKV] Magic link mail failed for {email}: {resp.status_code}")
        return False
    except Exception as e:
        print(f"[SKV] Magic link mail error for {email}: {e}")
        return False


def _hash_magic_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def ensure_magic_links_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS magic_links (
            token_hash TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            used_at REAL DEFAULT NULL,
            ip TEXT DEFAULT ''
        )"""
    )


def ensure_users_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS users (
            email TEXT PRIMARY KEY, password_hash TEXT, confirmed INTEGER DEFAULT 0,
            confirmation_code TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"""
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    if "confirm_via" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN confirm_via TEXT")


def ensure_personal_user_db(email: str, metadata_dir: str = "/data/skv/metadata_store") -> None:
    """Create personal SQLite DB tables for a newly registered user."""
    try:
        from app.account_memory import account_db_name as _adn
        db_name = _adn(email)
        os.makedirs(metadata_dir, exist_ok=True)
        user_conn = sqlite3.connect(os.path.join(metadata_dir, f"{db_name}.db"), timeout=30)
        try:
            user_cur = user_conn.cursor()
            user_cur.execute("CREATE TABLE IF NOT EXISTS event_metadata (event_id TEXT PRIMARY KEY, time_str TEXT, essence TEXT, messages_count INTEGER, links_json TEXT, topics_json TEXT, raw_dialogue TEXT, subject TEXT, action TEXT, object TEXT, status TEXT, metric_value REAL, kind TEXT DEFAULT 'dialogue', source TEXT DEFAULT '', project TEXT DEFAULT '')")
            user_cur.execute("CREATE TABLE IF NOT EXISTS shelves (slug TEXT PRIMARY KEY, description TEXT, created_at TEXT)")
            user_cur.execute("CREATE TABLE IF NOT EXISTS personal_vectors (event_id TEXT PRIMARY KEY, vector_blob BLOB)")
            user_cur.execute("CREATE TABLE IF NOT EXISTS summary_l1 (session_id TEXT, user_id TEXT, topic TEXT, summary_text TEXT, summary_json TEXT, message_count INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            user_cur.execute("CREATE TABLE IF NOT EXISTS summary_l2 (user_id TEXT, map_json TEXT, themes_json TEXT, timeline_json TEXT, session_count INTEGER, last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            user_cur.execute("CREATE TABLE IF NOT EXISTS chat_sessions (session_id TEXT PRIMARY KEY, user_id TEXT, messages_json TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            user_cur.execute("CREATE TABLE IF NOT EXISTS experience_cubes (cube_id TEXT PRIMARY KEY, topic TEXT, essence TEXT, rules_markdown TEXT, evidence TEXT, session_id TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            user_conn.commit()
        finally:
            user_conn.close()
    except Exception as e:
        print(f"Failed to create user DB: {e}")


def reset_rate_limits() -> None:
    """Test helper to clear in-memory rate-limit windows."""
    with _RL_LOCK:
        _MAGIC_EMAIL_LAST.clear()
        _MAGIC_IP_HITS.clear()
        _RESEND_EMAIL_LAST.clear()
    reset_github_oauth_states()


def reset_github_oauth_states() -> None:
    """Test helper to clear in-memory GitHub OAuth CSRF states."""
    with _GH_STATE_LOCK:
        _GH_OAUTH_STATES.clear()


def check_magic_rate_limit(
    email: str,
    ip: str,
    now: float | None = None,
    email_cooldown_sec: int = MAGIC_EMAIL_COOLDOWN_SEC,
    ip_limit: int = MAGIC_IP_LIMIT,
    ip_window_sec: int = MAGIC_IP_WINDOW_SEC,
) -> tuple[bool, str, int]:
    """Enforce per-email cooldown and per-IP sliding window for magic links.

    Returns (allowed, error_detail, retry_after_sec).
    """
    ts = now if now is not None else time.time()
    norm_email = (email or "").strip().lower()
    norm_ip = (ip or "unknown").strip()
    with _RL_LOCK:
        last_email = _MAGIC_EMAIL_LAST.get(norm_email, 0.0)
        if last_email and ts - last_email < email_cooldown_sec:
            retry = max(1, int(email_cooldown_sec - (ts - last_email)))
            return False, f"A magic link was just sent. Wait {retry}s and try again.", retry
        cutoff = ts - ip_window_sec
        hits = [t for t in _MAGIC_IP_HITS[norm_ip] if t > cutoff]
        if len(hits) >= ip_limit:
            _MAGIC_IP_HITS[norm_ip] = hits
            retry = max(1, int(ip_window_sec - (ts - hits[0])))
            return False, "Too many magic link requests from this address. Please try again later.", retry
        hits.append(ts)
        _MAGIC_IP_HITS[norm_ip] = hits
        _MAGIC_EMAIL_LAST[norm_email] = ts
        if len(_MAGIC_EMAIL_LAST) > 5000:
            for k in [k for k, v in _MAGIC_EMAIL_LAST.items() if ts - v > 3600]:
                _MAGIC_EMAIL_LAST.pop(k, None)
        if len(_MAGIC_IP_HITS) > 5000:
            for k in [k for k, v in list(_MAGIC_IP_HITS.items()) if not v or max(v) <= cutoff]:
                _MAGIC_IP_HITS.pop(k, None)
        return True, "", 0


def create_magic_link(
    conn: sqlite3.Connection,
    email: str,
    ip: str = "",
    ttl_sec: int | None = None,
    now: float | None = None,
) -> dict:
    """Insert a new single-use expiring magic link token and return plaintext token + metadata."""
    ensure_magic_links_table(conn)
    ts = now if now is not None else time.time()
    ttl = ttl_sec if ttl_sec is not None else get_magic_ttl_sec()
    raw_token = "skm_" + secrets.token_urlsafe(32)
    token_hash = _hash_magic_token(raw_token)
    expires_at = ts + ttl
    # Opportunistic cleanup of expired tokens older than 1 day
    conn.execute("DELETE FROM magic_links WHERE expires_at < ?", (ts - 86400,))
    conn.execute(
        "INSERT INTO magic_links (token_hash, email, created_at, expires_at, used_at, ip) "
        "VALUES (?, ?, ?, ?, NULL, ?)",
        (token_hash, email.strip(), ts, expires_at, (ip or "")[:64]),
    )
    conn.commit()
    return {"token": raw_token, "expires_in": ttl, "expires_at": expires_at}


def consume_magic_link(
    conn: sqlite3.Connection,
    raw_token: str,
    now: float | None = None,
) -> tuple[str | None, str | None]:
    """Validate and atomically mark a magic link token as used.

    Returns (email, None) on success, or (None, error_code) where error_code in
    {'invalid', 'used', 'expired'}.
    """
    ensure_magic_links_table(conn)
    tok = (raw_token or "").strip()
    if not tok or not tok.startswith("skm_"):
        return None, "invalid"
    ts = now if now is not None else time.time()
    token_hash = _hash_magic_token(tok)
    cur = conn.cursor()
    row = cur.execute(
        "SELECT email, expires_at, used_at FROM magic_links WHERE token_hash = ?",
        (token_hash,),
    ).fetchone()
    if not row:
        return None, "invalid"
    email, expires_at, used_at = row[0], float(row[1]), row[2]
    if used_at is not None:
        return None, "used"
    if expires_at <= ts:
        return None, "expired"
    # Atomic single-use claim
    cur.execute(
        "UPDATE magic_links SET used_at = ? WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
        (ts, token_hash, ts),
    )
    if cur.rowcount != 1:
        return None, "used"
    conn.commit()
    return email, None


def complete_magic_verify(
    conn: sqlite3.Connection,
    raw_token: str,
    now: float | None = None,
    metadata_dir: str = "/data/skv/metadata_store",
    check_quota: bool = True,
) -> tuple[dict | None, dict | None]:
    """Verify a magic link, create/confirm/log into the account, and issue ready keys.

    Returns (result_dict, error_dict). On error, error_dict has {'status': int, 'detail': ...}.
    """
    from app import api_keys as _ak
    from app.security import hash_password as _hp

    email, err = consume_magic_link(conn, raw_token, now=now)
    if err is not None or not email:
        msg_map = {
            "invalid": "Invalid magic link. Request a new one.",
            "used": "This magic link has already been used. Request a new one.",
            "expired": "This magic link has expired. Request a new one.",
        }
        return None, {"status": 400, "detail": msg_map.get(err, "Invalid magic link"), "error": err or "invalid"}

    ensure_users_table(conn)
    cur = conn.cursor()
    row = cur.execute("SELECT email, confirmed FROM users WHERE email = ?", (email,)).fetchone()

    is_new = False
    issued_agent = None
    issued_url_tok = None

    if not row:
        from app.account_ids import conflicting_accounts as _conf, registered_emails as _regs
        if _conf(email, _regs(cur)):
            return None, {"status": 409, "detail": "This address cannot be used (its storage name is taken). Use another address."}
        if check_quota:
            from app.viral_safeguards import check_daily_signup_quota
            q_err = check_daily_signup_quota(cur)
            if q_err is not None:
                return None, {"status": 429, "content": q_err, "detail": q_err.get("detail", "Daily signup limit reached")}
        is_new = True
        pw_hash = _hp(secrets.token_urlsafe(32))
        cur.execute(
            "INSERT INTO users (email, password_hash, confirmed, confirmation_code, confirm_via) "
            "VALUES (?, ?, 1, NULL, 'magic_link')",
            (email, pw_hash),
        )
        issued_agent = _ak.issue_named(email, _ak.PRIMARY_NAME, conn=conn)
        issued_url_tok = _ak.issue_url_token(email, issued_agent["chain_id"], label="quick-connect", conn=conn)
        session_key = _ak.issue_session(email, conn=conn)
        conn.commit()
        ensure_personal_user_db(email, metadata_dir=metadata_dir)
    elif not row[1]:
        is_new = True
        pw_hash = _hp(secrets.token_urlsafe(32))
        cur.execute(
            "UPDATE users SET confirmed = 1, confirmation_code = NULL, confirm_via = 'magic_link', "
            "password_hash = ? WHERE email = ?",
            (pw_hash, email),
        )
        _ak.ensure_schema(conn)
        cur.execute("UPDATE user_api_keys SET is_active = 0 WHERE user_id = ?", (email,))
        issued_agent = _ak.issue_named(email, _ak.PRIMARY_NAME, conn=conn)
        issued_url_tok = _ak.issue_url_token(email, issued_agent["chain_id"], label="quick-connect", conn=conn)
        session_key = _ak.issue_session(email, conn=conn)
        conn.commit()
    else:
        existing_keys = [k for k in _ak.list_keys(email, conn=conn, include_session=False) if k.get("active")]
        if not existing_keys:
            issued_agent = _ak.issue_named(email, _ak.PRIMARY_NAME, conn=conn)
            issued_url_tok = _ak.issue_url_token(email, issued_agent["chain_id"], label="quick-connect", conn=conn)
        session_key = _ak.issue_session(email, conn=conn)
        conn.commit()

    out = {
        "status": "ok",
        "is_new": is_new,
        "user_id": email,
        "api_key": session_key,
        "message": "Signed in via magic link!",
    }
    if issued_agent:
        out["agent_key"] = issued_agent["api_key"]
        out["agent_name"] = issued_agent["name"]
        out["chain_id"] = issued_agent["chain_id"]
    if issued_url_tok:
        out["url_token"] = issued_url_tok["token"]
    return out, None


def build_github_callback_redirect(result: dict) -> str:
    """Build the /profile#... fragment redirect URL (never query string)."""
    frag_params = {
        "gh_key": result["api_key"],
        "gh_email": result["user_id"],
    }
    if result.get("agent_key"):
        frag_params["gh_agent_key"] = result["agent_key"]
    if result.get("url_token"):
        frag_params["gh_url_token"] = result["url_token"]
    return f"/profile#{urlencode(frag_params)}"


def complete_github_oauth_callback(
    conn: sqlite3.Connection,
    *,
    code: str,
    state: str,
    cookie_state: str,
    error: str = "",
    now: float | None = None,
    metadata_dir: str = "/data/skv/metadata_store",
    check_quota: bool = True,
) -> tuple[dict | None, dict | None]:
    """End-to-end GitHub OAuth callback orchestration.

    Returns (success_dict_with_redirect_url, error_dict).
    """
    cfg = get_github_oauth_config()
    if not cfg["enabled"]:
        return None, {"status": 503, "detail": "GitHub OAuth is not enabled"}
    if error:
        return None, {"status": 400, "detail": f"GitHub OAuth error: {error}"}
    if not (code or "").strip() or not (state or "").strip():
        return None, {"status": 400, "detail": "Missing OAuth code or state"}

    ok, state_err = consume_github_oauth_state(state, cookie_state, now=now)
    if not ok:
        return None, {"status": 400, "detail": state_err or "Invalid or expired OAuth state"}

    try:
        access_token = exchange_github_code(
            code.strip(),
            client_id=cfg["client_id"],
            client_secret=cfg["client_secret"],
            redirect_uri=cfg["redirect_uri"],
            timeout=10.0,
        )
    except Exception as e:
        return None, {"status": 400, "detail": f"GitHub token exchange failed: {e}"}

    try:
        user_data, emails_data = fetch_github_user_and_emails(access_token, timeout=10.0)
    except Exception as e:
        return None, {"status": 502, "detail": f"Failed to fetch GitHub profile: {e}"}

    email = select_verified_github_email(emails_data, user_data)
    if not email:
        return None, {
            "status": 400,
            "detail": "No verified email address found on your GitHub account.",
        }

    result, err = provision_github_account(
        conn,
        email,
        metadata_dir=metadata_dir,
        check_quota=check_quota,
    )
    if err is not None:
        return None, err

    result["redirect_url"] = build_github_callback_redirect(result)
    return result, None


def prepare_resend_confirmation(
    conn: sqlite3.Connection,
    email: str,
    now: float | None = None,
    cooldown_sec: int = RESEND_COOLDOWN_SEC,
) -> tuple[str | None, str | None, int]:
    """Rotate confirmation code for an unconfirmed account with per-email cooldown.

    Returns (new_code, error_code, retry_after_sec).
    error_code in {None, 'not_found', 'already_confirmed', 'rate_limited'}.
    """
    ensure_users_table(conn)
    norm = (email or "").strip()
    row = conn.execute("SELECT email, confirmed FROM users WHERE email = ?", (norm,)).fetchone()
    if not row:
        return None, "not_found", 0
    if row[1]:
        return None, "already_confirmed", 0
    ts = now if now is not None else time.time()
    key = norm.lower()
    with _RL_LOCK:
        last = _RESEND_EMAIL_LAST.get(key, 0.0)
        if last and ts - last < cooldown_sec:
            retry = max(1, int(cooldown_sec - (ts - last)))
            return None, "rate_limited", retry
        _RESEND_EMAIL_LAST[key] = ts
    code = secrets.token_hex(4).upper()
    conn.execute("UPDATE users SET confirmation_code = ? WHERE email = ? AND confirmed = 0", (code, norm))
    conn.commit()
    return code, None, 0


# ---------------------------------------------------------------------------
# FIX #4: 1-Click GitHub OAuth helpers
# ---------------------------------------------------------------------------

def get_github_oauth_config() -> dict:
    """Read GitHub OAuth configuration from environment variables."""
    def _env_or_vault(key: str) -> str:
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
        for vp in ("/run/skv_vault/github_oauth.env",):
            if os.path.isfile(vp):
                try:
                    with open(vp, "r", encoding="utf-8") as vf:
                        for ln in vf:
                            ln = ln.strip()
                            if ln.startswith(key + "="):
                                return ln.split("=", 1)[1].strip()
                except Exception:
                    pass
        return ""

    client_id = _env_or_vault("SKV_GITHUB_OAUTH_CLIENT_ID")
    client_secret = _env_or_vault("SKV_GITHUB_OAUTH_CLIENT_SECRET")
    redirect_uri = (
        (os.environ.get("SKV_GITHUB_OAUTH_REDIRECT_URI") or "").strip()
        or DEFAULT_GITHUB_REDIRECT_URI
    )
    return {
        "enabled": bool(client_id and client_secret),
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
    }


def is_github_oauth_enabled() -> bool:
    return get_github_oauth_config()["enabled"]


def create_github_oauth_state(
    now: float | None = None,
    ttl_sec: int = GITHUB_OAUTH_STATE_TTL_SEC,
) -> str:
    """Generate and store a single-use CSRF state token with bounded memory."""
    ts = now if now is not None else time.time()
    state = secrets.token_urlsafe(32)
    with _GH_STATE_LOCK:
        if len(_GH_OAUTH_STATES) > 5000:
            expired = [k for k, exp in _GH_OAUTH_STATES.items() if exp <= ts]
            for k in expired:
                _GH_OAUTH_STATES.pop(k, None)
            if len(_GH_OAUTH_STATES) > 5000:
                oldest = sorted(_GH_OAUTH_STATES.items(), key=lambda kv: kv[1])
                for k, _ in oldest[: len(_GH_OAUTH_STATES) - 4000]:
                    _GH_OAUTH_STATES.pop(k, None)
        _GH_OAUTH_STATES[state] = ts + ttl_sec
    return state


def consume_github_oauth_state(
    state: str,
    cookie_state: str,
    now: float | None = None,
) -> tuple[bool, str]:
    """Validate and atomically consume a GitHub OAuth CSRF state token.

    Requires BOTH a matching cookie_state AND a valid unexpired server-side state.
    """
    st = (state or "").strip()
    ck = (cookie_state or "").strip()
    if not st or not ck:
        return False, "Missing OAuth state"
    if not secrets.compare_digest(st, ck):
        return False, "Mismatched OAuth state"
    ts = now if now is not None else time.time()
    with _GH_STATE_LOCK:
        exp = _GH_OAUTH_STATES.pop(st, None)
    if exp is None or exp <= ts:
        return False, "Invalid or expired OAuth state"
    return True, ""


def build_github_authorize_url(state: str, cfg: dict | None = None) -> str:
    """Build the GitHub OAuth authorize redirect URL."""
    c = cfg or get_github_oauth_config()
    qs = urlencode(
        {
            "client_id": c["client_id"],
            "redirect_uri": c["redirect_uri"],
            "scope": "read:user user:email",
            "state": state,
        }
    )
    return f"https://github.com/login/oauth/authorize?{qs}"


def exchange_github_code(
    code: str,
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    timeout: float = 10.0,
) -> str:
    """Exchange a GitHub OAuth authorization code for an access token."""
    import httpx

    resp = httpx.post(
        "https://github.com/login/oauth/access_token",
        headers={"Accept": "application/json", "User-Agent": "SKV-Network"},
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    token = (payload.get("access_token") or "").strip()
    if not token:
        err_desc = payload.get("error_description") or payload.get("error") or "Missing access_token"
        raise ValueError(f"GitHub token exchange failed: {err_desc}")
    return token


def fetch_github_user_and_emails(
    access_token: str,
    *,
    timeout: float = 10.0,
) -> tuple[dict, list[dict]]:
    """Fetch authenticated GitHub user profile and verified email list."""
    import httpx

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "SKV-Network",
    }
    with httpx.Client(timeout=timeout) as client:
        u_resp = client.get("https://api.github.com/user", headers=headers)
        u_resp.raise_for_status()
        user_data = u_resp.json()

        e_resp = client.get("https://api.github.com/user/emails", headers=headers)
        e_resp.raise_for_status()
        emails_data = e_resp.json()

    if not isinstance(user_data, dict):
        user_data = {}
    if not isinstance(emails_data, list):
        emails_data = []
    return user_data, emails_data


def select_verified_github_email(emails: list[dict], user: dict | None = None) -> str | None:
    """Pick primary verified email, falling back to any verified email.

    Never trusts unverified emails.
    """
    verified: list[dict] = []
    for entry in emails or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("verified") is True and is_valid_email(entry.get("email") or ""):
            verified.append(entry)
    for entry in verified:
        if entry.get("primary") is True:
            return entry["email"].strip().lower()
    if verified:
        return verified[0]["email"].strip().lower()
    return None


def provision_github_account(
    conn: sqlite3.Connection,
    email: str,
    *,
    metadata_dir: str = "/data/skv/metadata_store",
    check_quota: bool = True,
) -> tuple[dict | None, dict | None]:
    """Provision or sign into an SKV account for a verified GitHub email.

    Prevents pre-hijacking of unconfirmed accounts by overwriting password_hash
    with a random secret and deactivating any pre-existing unconfirmed API keys.
    """
    from app import api_keys as _ak
    from app.security import hash_password as _hp

    norm_email = (email or "").strip().lower()
    if not is_valid_email(norm_email):
        return None, {"status": 400, "detail": "Valid verified email required"}

    ensure_users_table(conn)
    cur = conn.cursor()
    row = cur.execute(
        "SELECT email, confirmed FROM users WHERE lower(email) = lower(?)",
        (norm_email,),
    ).fetchone()

    is_new = False
    issued_agent = None
    issued_url_tok = None
    db_email = row[0] if row else norm_email

    if not row:
        from app.account_ids import conflicting_accounts as _conf, registered_emails as _regs
        if _conf(db_email, _regs(cur)):
            return None, {"status": 409, "detail": "This address cannot be used (its storage name is taken). Use another address."}
        if check_quota:
            from app.viral_safeguards import check_daily_signup_quota
            q_err = check_daily_signup_quota(cur)
            if q_err is not None:
                return None, {"status": 429, "content": q_err, "detail": q_err.get("detail", "Daily signup limit reached")}
        is_new = True
        pw_hash = _hp(secrets.token_urlsafe(32))
        cur.execute(
            "INSERT INTO users (email, password_hash, confirmed, confirmation_code, confirm_via) "
            "VALUES (?, ?, 1, NULL, 'github_oauth')",
            (db_email, pw_hash),
        )
        issued_agent = _ak.issue_named(db_email, _ak.PRIMARY_NAME, conn=conn)
        issued_url_tok = _ak.issue_url_token(db_email, issued_agent["chain_id"], label="quick-connect", conn=conn)
        session_key = _ak.issue_session(db_email, conn=conn)
        conn.commit()
        ensure_personal_user_db(db_email, metadata_dir=metadata_dir)
    elif not row[1]:
        # Unconfirmed account pre-hijack protection: overwrite password hash,
        # deactivate any pre-existing unconfirmed keys, then issue fresh keys.
        is_new = True
        pw_hash = _hp(secrets.token_urlsafe(32))
        cur.execute(
            "UPDATE users SET confirmed = 1, confirmation_code = NULL, confirm_via = 'github_oauth', "
            "password_hash = ? WHERE email = ?",
            (pw_hash, db_email),
        )
        _ak.ensure_schema(conn)
        cur.execute("UPDATE user_api_keys SET is_active = 0 WHERE user_id = ?", (db_email,))
        issued_agent = _ak.issue_named(db_email, _ak.PRIMARY_NAME, conn=conn)
        issued_url_tok = _ak.issue_url_token(db_email, issued_agent["chain_id"], label="quick-connect", conn=conn)
        session_key = _ak.issue_session(db_email, conn=conn)
        conn.commit()
        ensure_personal_user_db(db_email, metadata_dir=metadata_dir)
    else:
        existing_keys = [k for k in _ak.list_keys(db_email, conn=conn, include_session=False) if k.get("active")]
        if not existing_keys:
            issued_agent = _ak.issue_named(db_email, _ak.PRIMARY_NAME, conn=conn)
            issued_url_tok = _ak.issue_url_token(db_email, issued_agent["chain_id"], label="quick-connect", conn=conn)
        session_key = _ak.issue_session(db_email, conn=conn)
        conn.commit()

    out = {
        "status": "ok",
        "is_new": is_new,
        "user_id": db_email,
        "api_key": session_key,
    }
    if issued_agent:
        out["agent_key"] = issued_agent["api_key"]
        out["agent_name"] = issued_agent["name"]
        out["chain_id"] = issued_agent["chain_id"]
    if issued_url_tok:
        out["url_token"] = issued_url_tok["token"]
    return out, None


def build_github_callback_redirect(result: dict) -> str:
    """Build the /profile#... fragment redirect URL (never query string)."""
    frag_params = {
        "gh_key": result["api_key"],
        "gh_email": result["user_id"],
    }
    if result.get("agent_key"):
        frag_params["gh_agent_key"] = result["agent_key"]
    if result.get("url_token"):
        frag_params["gh_url_token"] = result["url_token"]
    return f"/profile#{urlencode(frag_params)}"


def complete_github_oauth_callback(
    conn: sqlite3.Connection,
    *,
    code: str,
    state: str,
    cookie_state: str,
    error: str = "",
    now: float | None = None,
    metadata_dir: str = "/data/skv/metadata_store",
    check_quota: bool = True,
) -> tuple[dict | None, dict | None]:
    """End-to-end GitHub OAuth callback orchestration.

    Returns (success_dict_with_redirect_url, error_dict).
    """
    cfg = get_github_oauth_config()
    if not cfg["enabled"]:
        return None, {"status": 503, "detail": "GitHub OAuth is not enabled"}
    if error:
        return None, {"status": 400, "detail": f"GitHub OAuth error: {error}"}
    if not (code or "").strip() or not (state or "").strip():
        return None, {"status": 400, "detail": "Missing OAuth code or state"}

    ok, state_err = consume_github_oauth_state(state, cookie_state, now=now)
    if not ok:
        return None, {"status": 400, "detail": state_err or "Invalid or expired OAuth state"}

    try:
        access_token = exchange_github_code(
            code.strip(),
            client_id=cfg["client_id"],
            client_secret=cfg["client_secret"],
            redirect_uri=cfg["redirect_uri"],
            timeout=10.0,
        )
    except Exception as e:
        return None, {"status": 400, "detail": f"GitHub token exchange failed: {e}"}

    try:
        user_data, emails_data = fetch_github_user_and_emails(access_token, timeout=10.0)
    except Exception as e:
        return None, {"status": 502, "detail": f"Failed to fetch GitHub profile: {e}"}

    email = select_verified_github_email(emails_data, user_data)
    if not email:
        return None, {
            "status": 400,
            "detail": "No verified email address found on your GitHub account.",
        }

    result, err = provision_github_account(
        conn,
        email,
        metadata_dir=metadata_dir,
        check_quota=check_quota,
    )
    if err is not None:
        return None, err

    result["redirect_url"] = build_github_callback_redirect(result)
    return result, None
