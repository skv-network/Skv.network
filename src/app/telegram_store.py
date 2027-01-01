"""T182: Storage layer for Personal Telegram (allowlist, identity ledger, whitelist, encrypted drafts, audit).

All tables live in shared_master.db via app.vault._db() (PRAGMA secure_delete=ON) so
production and temporary pytest SQLite DBs share one atomic store.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timezone
from typing import Callable

from app import vault
from app.telegram_guard import PeerDeniedError, is_denied_peer

CONSENT_VERSION = "t182-v0.1"
DRAFT_TTL_S = 900  # 15 minutes
PUBLIC_BASE = (os.environ.get("SKV_PUBLIC_URL") or "https://skv.network").rstrip("/")

# Optional Phase 2 hook (e.g. Telegram Mini App push notification).
_DRAFT_CREATED_HOOK: Callable[[str, dict], None] | None = None


def set_draft_created_hook(fn: Callable[[str, dict], None] | None) -> None:
    global _DRAFT_CREATED_HOOK
    _DRAFT_CREATED_HOOK = fn


def notify_draft_ready(owner_id: str, draft_meta: dict) -> None:
    if _DRAFT_CREATED_HOOK is not None:
        try:
            _DRAFT_CREATED_HOOK(owner_id, draft_meta)
        except Exception:
            pass


def ensure_schema(c) -> None:
    """Idempotently create all T182 tables and indexes in SQLite."""
    c.execute("""CREATE TABLE IF NOT EXISTS tg_account_allowlist (
        owner_id    TEXT PRIMARY KEY,
        enabled     INTEGER NOT NULL DEFAULT 1,
        added_by    TEXT NOT NULL DEFAULT 'owner',
        note        TEXT DEFAULT '',
        created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS tg_identity_ledger (
        tg_user_id_hash  TEXT PRIMARY KEY,
        bound_owner_id   TEXT NOT NULL,
        first_seen_at    INTEGER NOT NULL,
        is_frozen        INTEGER NOT NULL DEFAULT 0,
        frozen_reason    TEXT DEFAULT '',
        frozen_at        TEXT,
        last_alert_at    INTEGER DEFAULT 0,
        updated_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS tg_connections (
        owner_id          TEXT NOT NULL,
        chain_id          TEXT NOT NULL,
        conn_id           TEXT NOT NULL DEFAULT 'telegram_personal',
        tg_user_id_hash   TEXT NOT NULL,
        tg_username_hint  TEXT DEFAULT '',
        vault_secret_name TEXT NOT NULL,
        device_model      TEXT NOT NULL DEFAULT 'SKV Assistant',
        proxy_profile     TEXT NOT NULL DEFAULT 'default',
        consent_version   TEXT NOT NULL,
        consent_at        TEXT NOT NULL,
        consent_ip_hash   TEXT NOT NULL,
        status            TEXT NOT NULL DEFAULT 'active',
        frozen_reason     TEXT DEFAULT '',
        frozen_at         TEXT,
        revoked_at        TEXT,
        created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (owner_id, chain_id, conn_id)
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS ix_tg_conn_uid_hash ON tg_connections(tg_user_id_hash)")
    cols = {row[1] for row in c.execute("PRAGMA table_info(tg_connections)")}
    if "include_new_chats" not in cols:
        c.execute(
            "ALTER TABLE tg_connections ADD COLUMN include_new_chats INTEGER NOT NULL DEFAULT 0"
        )
    if "include_new_since" not in cols:
        c.execute(
            "ALTER TABLE tg_connections ADD COLUMN include_new_since TEXT NOT NULL DEFAULT ''"
        )
    if "allow_saved_messages" not in cols:
        c.execute(
            "ALTER TABLE tg_connections ADD COLUMN allow_saved_messages INTEGER NOT NULL DEFAULT 1"
        )
    if "save_saved_to_memory" not in cols:
        c.execute(
            "ALTER TABLE tg_connections ADD COLUMN save_saved_to_memory INTEGER NOT NULL DEFAULT 1"
        )
    if "saved_memory_hwm" not in cols:
        c.execute("ALTER TABLE tg_connections ADD COLUMN saved_memory_hwm INTEGER")
    c.execute("""CREATE TABLE IF NOT EXISTS tg_chat_cards (
        owner_id   TEXT NOT NULL,
        chain_id   TEXT NOT NULL,
        conn_id    TEXT NOT NULL,
        peer_key   TEXT NOT NULL,
        card       TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (owner_id, chain_id, conn_id, peer_key)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS tg_chat_notes (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id   TEXT NOT NULL,
        chain_id   TEXT NOT NULL,
        conn_id    TEXT NOT NULL,
        peer_key   TEXT NOT NULL,
        note       TEXT NOT NULL,
        link       TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS ix_tg_chat_notes_peer ON tg_chat_notes(owner_id, chain_id, conn_id, peer_key, id)")
    c.execute("""CREATE TABLE IF NOT EXISTS tg_allowed_chats (
        owner_id            TEXT NOT NULL,
        chain_id            TEXT NOT NULL,
        conn_id             TEXT NOT NULL,
        peer_id             INTEGER NOT NULL,
        peer_type           TEXT NOT NULL,
        peer_title          TEXT NOT NULL DEFAULT '',
        peer_username       TEXT DEFAULT '',
        folder_id           INTEGER,
        is_existing_contact INTEGER NOT NULL DEFAULT 0,
        allow_read          INTEGER NOT NULL DEFAULT 1,
        allow_draft         INTEGER NOT NULL DEFAULT 1,
        added_via           TEXT NOT NULL DEFAULT 'setup_wizard',
        created_at          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (owner_id, chain_id, conn_id, peer_id)
    )""")
    chat_cols = {row[1] for row in c.execute("PRAGMA table_info(tg_allowed_chats)")}
    if "access_hash" not in chat_cols:
        c.execute("ALTER TABLE tg_allowed_chats ADD COLUMN access_hash INTEGER")
    c.execute("""CREATE TABLE IF NOT EXISTS tg_drafts (
        draft_id            TEXT PRIMARY KEY,
        owner_id            TEXT NOT NULL,
        chain_id            TEXT NOT NULL,
        conn_id             TEXT NOT NULL,
        tg_user_id_hash     TEXT NOT NULL,
        peer_id             INTEGER NOT NULL,
        peer_title          TEXT NOT NULL DEFAULT '',
        is_stranger         INTEGER NOT NULL DEFAULT 0,
        reply_to_msg_id     INTEGER,
        text_nonce          BLOB,
        text_ct             BLOB,
        norm_sha256         TEXT NOT NULL,
        shingle_sig         TEXT NOT NULL,
        confirm_token_hash  TEXT UNIQUE,
        status              TEXT NOT NULL DEFAULT 'pending_confirm',
        created_by_agent    TEXT DEFAULT '',
        created_at          INTEGER NOT NULL,
        expires_at          INTEGER NOT NULL,
        confirmed_at        TEXT,
        confirmed_via       TEXT DEFAULT '',
        sent_at             INTEGER,
        tg_msg_id           INTEGER
    )""")
    draft_cols = {row[1] for row in c.execute("PRAGMA table_info(tg_drafts)")}
    if "file_name" not in draft_cols:
        c.execute("ALTER TABLE tg_drafts ADD COLUMN file_name TEXT NOT NULL DEFAULT ''")
    if "file_ref" not in draft_cols:
        c.execute("ALTER TABLE tg_drafts ADD COLUMN file_ref TEXT NOT NULL DEFAULT ''")
    c.execute("CREATE INDEX IF NOT EXISTS ix_tg_drafts_owner_status ON tg_drafts(owner_id, chain_id, status, expires_at)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_tg_drafts_uid_window ON tg_drafts(tg_user_id_hash, created_at)")
    c.execute("""CREATE TABLE IF NOT EXISTS tg_audit_log (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_epoch         INTEGER NOT NULL,
        ts_iso           TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        owner_id         TEXT NOT NULL,
        chain_id         TEXT NOT NULL,
        tg_user_id_hash  TEXT DEFAULT '',
        action           TEXT NOT NULL,
        peer_id          INTEGER,
        is_stranger      INTEGER DEFAULT 0,
        norm_sha256      TEXT DEFAULT '',
        shingle_sig      TEXT DEFAULT '',
        ok               INTEGER NOT NULL DEFAULT 1,
        reason           TEXT DEFAULT ''
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS ix_tg_audit_window ON tg_audit_log(tg_user_id_hash, action, ts_epoch)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_tg_audit_ts ON tg_audit_log(ts_iso)")
    c.execute("""CREATE TABLE IF NOT EXISTS tg_emergency_tokens (
        token_hash  TEXT PRIMARY KEY,
        owner_id    TEXT NOT NULL,
        chain_id    TEXT NOT NULL,
        conn_id     TEXT NOT NULL,
        purpose     TEXT NOT NULL DEFAULT 'revoke',
        expires_at  INTEGER NOT NULL,
        used        INTEGER NOT NULL DEFAULT 0,
        created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")


def _th(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def _raw_vault_key() -> bytes:
    raw = base64.b64decode(open(vault.KEY_FILE).read().strip())
    if len(raw) != 32:
        raise RuntimeError("vault master key must be 32 bytes")
    return raw


def tg_uid_hash(tg_user_id: int) -> str:
    """Deterministic HMAC-SHA256 of Telegram user_id keyed by Vault master key."""
    return hmac.new(_raw_vault_key(), f"tg_uid:{int(tg_user_id)}".encode(), hashlib.sha256).hexdigest()


def consent_ip_hash(ip: str) -> str:
    """Salted 16-hex hash of client IP for consent audit (no raw IP stored)."""
    try:
        key = _raw_vault_key()
        return hmac.new(key, f"tg_ip:{ip or ''}".encode(), hashlib.sha256).hexdigest()[:16]
    except Exception:
        return hashlib.sha256(f"skv_tg_ip:{ip or ''}".encode()).hexdigest()[:16]


def mask_username(username: str) -> str:
    u = (username or "").strip().lstrip("@")
    if not u:
        return ""
    if len(u) <= 2:
        return f"@{u[0]}*"
    return f"@{u[0]}***{u[-1]}"


# ─── Closed Opt-In Allowlist ────────────────────────────────────────────────

def is_tg_allowlisted(owner_id: str) -> bool:
    """Two-tier closed opt-in allowlist (env SKV_TG_PERSONAL_ALLOWLIST + DB tg_account_allowlist). Fail-closed."""
    uid = (owner_id or "").strip().lower()
    if not uid:
        return False
    env_raw = os.environ.get("SKV_TG_PERSONAL_ALLOWLIST", "")
    env_set = {x.strip().lower() for x in env_raw.split(",") if x.strip()}
    if uid in env_set:
        return True
    c = vault._db()
    try:
        ensure_schema(c)
        row = c.execute(
            "SELECT enabled FROM tg_account_allowlist WHERE lower(owner_id)=?",
            (uid,),
        ).fetchone()
        return bool(row and int(row[0]) == 1)
    finally:
        c.close()


def require_allowlisted(owner_id: str) -> None:
    if not is_tg_allowlisted(owner_id):
        raise PermissionError("Telegram Personal v0.1 is available by closed opt-in invitation only")


def set_allowlist(owner_id: str, enabled: bool = True, added_by: str = "owner", note: str = "") -> dict:
    uid = (owner_id or "").strip().lower()
    if not uid:
        raise ValueError("owner_id required")
    c = vault._db()
    try:
        ensure_schema(c)
        c.execute(
            "INSERT INTO tg_account_allowlist (owner_id, enabled, added_by, note) VALUES (?,?,?,?) "
            "ON CONFLICT(owner_id) DO UPDATE SET enabled=excluded.enabled, added_by=excluded.added_by, note=excluded.note",
            (uid, 1 if enabled else 0, (added_by or "owner")[:80], (note or "")[:200]),
        )
        c.commit()
    finally:
        c.close()
    return {"ok": True, "owner_id": uid, "enabled": bool(enabled)}


# ─── Identity Ledger (Anti-Reset & Multi-Account Protection) ────────────────

def get_identity_ledger(uid_hash: str) -> dict | None:
    c = vault._db()
    try:
        ensure_schema(c)
        row = c.execute(
            "SELECT tg_user_id_hash, bound_owner_id, first_seen_at, is_frozen, frozen_reason, frozen_at, last_alert_at "
            "FROM tg_identity_ledger WHERE tg_user_id_hash=?",
            (uid_hash,),
        ).fetchone()
    finally:
        c.close()
    if not row:
        return None
    return {
        "tg_user_id_hash": row[0],
        "bound_owner_id": row[1],
        "first_seen_at": int(row[2]),
        "is_frozen": bool(row[3]),
        "frozen_reason": row[4] or "",
        "frozen_at": row[5],
        "last_alert_at": int(row[6] or 0),
    }


def upsert_identity_ledger(c, uid_hash: str, owner_id: str, now: int | None = None) -> dict:
    """Bind Telegram identity to owner_id without ever resetting first_seen_at or is_frozen."""
    ensure_schema(c)
    ts = int(now if now is not None else time.time())
    row = c.execute(
        "SELECT bound_owner_id, first_seen_at, is_frozen, frozen_reason, frozen_at, last_alert_at "
        "FROM tg_identity_ledger WHERE tg_user_id_hash=?",
        (uid_hash,),
    ).fetchone()
    if row:
        bound_owner = row[0]
        if bound_owner.lower() != owner_id.lower():
            raise PermissionError("This Telegram account is already bound to another SKV account")
        if int(row[2]):
            raise PermissionError(
                f"This Telegram account is frozen by SKV security circuit breaker ({row[3] or 'frozen'})"
            )
        return {
            "tg_user_id_hash": uid_hash,
            "bound_owner_id": bound_owner,
            "first_seen_at": int(row[1]),
            "is_frozen": bool(row[2]),
            "frozen_reason": row[3] or "",
            "frozen_at": row[4],
            "last_alert_at": int(row[5] or 0),
        }
    c.execute(
        "INSERT INTO tg_identity_ledger (tg_user_id_hash, bound_owner_id, first_seen_at, is_frozen, frozen_reason) "
        "VALUES (?,?,?,0,'')",
        (uid_hash, owner_id, ts),
    )
    return {
        "tg_user_id_hash": uid_hash,
        "bound_owner_id": owner_id,
        "first_seen_at": ts,
        "is_frozen": False,
        "frozen_reason": "",
        "frozen_at": None,
        "last_alert_at": 0,
    }


# ─── Connections ────────────────────────────────────────────────────────────

def upsert_tg_connection(
    c,
    *,
    owner_id: str,
    chain_id: str,
    conn_id: str,
    tg_user_id_hash: str,
    tg_username_hint: str,
    vault_secret_name: str,
    device_model: str = "SKV Assistant",
    proxy_profile: str = "default",
    consent_version: str = CONSENT_VERSION,
    consent_at: str = "",
    consent_ip_hash_val: str = "",
    status: str = "active",
) -> None:
    ensure_schema(c)
    cat = consent_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    c.execute(
        "INSERT INTO tg_connections "
        "(owner_id, chain_id, conn_id, tg_user_id_hash, tg_username_hint, vault_secret_name, "
        "device_model, proxy_profile, consent_version, consent_at, consent_ip_hash, status, frozen_reason, frozen_at, revoked_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?, '', NULL, NULL) "
        "ON CONFLICT(owner_id, chain_id, conn_id) DO UPDATE SET "
        "tg_user_id_hash=excluded.tg_user_id_hash, tg_username_hint=excluded.tg_username_hint, "
        "vault_secret_name=excluded.vault_secret_name, device_model=excluded.device_model, "
        "proxy_profile=excluded.proxy_profile, consent_version=excluded.consent_version, "
        "consent_at=excluded.consent_at, consent_ip_hash=excluded.consent_ip_hash, "
        "status=excluded.status, frozen_reason='', frozen_at=NULL, revoked_at=NULL, updated_at=CURRENT_TIMESTAMP",
        (
            owner_id, chain_id or "", conn_id, tg_user_id_hash, tg_username_hint,
            vault_secret_name, device_model, proxy_profile, consent_version, cat,
            consent_ip_hash_val, status,
        ),
    )


def get_tg_connection(owner_id: str, chain_id: str, conn_id: str = "telegram_personal") -> dict | None:
    c = vault._db()
    try:
        ensure_schema(c)
        row = c.execute(
            "SELECT owner_id, chain_id, conn_id, tg_user_id_hash, tg_username_hint, vault_secret_name, "
            "device_model, proxy_profile, consent_version, consent_at, consent_ip_hash, status, "
            "frozen_reason, frozen_at, revoked_at, created_at, updated_at, "
            "include_new_chats, include_new_since, allow_saved_messages, "
            "save_saved_to_memory, saved_memory_hwm "
            "FROM tg_connections WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        ).fetchone()
    finally:
        c.close()
    if not row:
        return None
    return {
        "owner_id": row[0],
        "chain_id": row[1],
        "conn_id": row[2],
        "tg_user_id_hash": row[3],
        "tg_username_hint": row[4] or "",
        "vault_secret_name": row[5],
        "device_model": row[6],
        "proxy_profile": row[7],
        "consent_version": row[8],
        "consent_at": row[9],
        "consent_ip_hash": row[10],
        "status": row[11],
        "frozen_reason": row[12] or "",
        "frozen_at": row[13],
        "revoked_at": row[14],
        "created_at": row[15],
        "updated_at": row[16],
        "include_new_chats": int(row[17] or 0),
        "include_new_since": row[18] or "",
        "allow_saved_messages": int(row[19] if row[19] is not None else 1),
        "save_saved_to_memory": int(row[20] if row[20] is not None else 1),
        "saved_memory_hwm": row[21],
    }


def chat_started_after(stamp, since_iso: str) -> bool:
    """True only when stamp is a real time at or after since_iso. A missing stamp is false."""
    if stamp is None or not since_iso:
        return False
    if isinstance(stamp, datetime):
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        started = stamp.timestamp()
    elif isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        started = float(stamp)
    else:
        return False
    try:
        since = datetime.strptime(since_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return False
    return started >= since


def set_include_new_chats(owner_id: str, chain_id: str, conn_id: str, enabled: bool) -> dict:
    """Opt in to future chats. Turning on stamps the moment. Off does not widen the list."""
    c = vault._db()
    try:
        ensure_schema(c)
        row = c.execute(
            "SELECT include_new_chats, include_new_since FROM tg_connections "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        ).fetchone()
        if not row:
            raise KeyError("Telegram connection is not configured")
        since = row[1] or ""
        if enabled:
            since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        c.execute(
            "UPDATE tg_connections SET include_new_chats=?, include_new_since=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (1 if enabled else 0, since if enabled else (row[1] or ""), owner_id, chain_id or "", conn_id),
        )
        c.commit()
    finally:
        c.close()
    return {"ok": True, "include_new_chats": bool(enabled), "include_new_since": since if enabled else (row[1] or "")}


def set_allow_saved_messages(owner_id: str, chain_id: str, conn_id: str, enabled: bool) -> dict:
    """Saved Messages is on until the owner turns it off. Sending still needs confirmation."""
    c = vault._db()
    try:
        ensure_schema(c)
        row = c.execute(
            "SELECT allow_saved_messages FROM tg_connections "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        ).fetchone()
        if not row:
            raise KeyError("Telegram connection is not configured")
        c.execute(
            "UPDATE tg_connections SET allow_saved_messages=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (1 if enabled else 0, owner_id, chain_id or "", conn_id),
        )
        c.commit()
    finally:
        c.close()
    return {"ok": True, "allow_saved_messages": bool(enabled)}


def set_save_saved_to_memory(owner_id: str, chain_id: str, conn_id: str, enabled: bool) -> dict:
    """Copy new Saved Messages into this owner's memory line. On until the owner turns it off."""
    c = vault._db()
    try:
        ensure_schema(c)
        row = c.execute(
            "SELECT save_saved_to_memory FROM tg_connections "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        ).fetchone()
        if not row:
            raise KeyError("Telegram connection is not configured")
        c.execute(
            "UPDATE tg_connections SET save_saved_to_memory=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (1 if enabled else 0, owner_id, chain_id or "", conn_id),
        )
        c.commit()
    finally:
        c.close()
    return {"ok": True, "save_saved_to_memory": bool(enabled)}


def list_saved_memory_connections() -> list[dict]:
    """Every active connection with the memory switch on. Not limited to one owner."""
    c = vault._db()
    try:
        ensure_schema(c)
        rows = c.execute(
            "SELECT owner_id, chain_id, conn_id FROM tg_connections "
            "WHERE status='active' AND COALESCE(save_saved_to_memory, 1)=1"
        ).fetchall()
    finally:
        c.close()
    out = []
    for owner_id, chain_id, conn_id in rows:
        row = get_tg_connection(owner_id, chain_id or "", conn_id)
        if row:
            out.append(row)
    return out


def set_saved_memory_hwm(owner_id: str, chain_id: str, conn_id: str, hwm: int) -> None:
    c = vault._db()
    try:
        ensure_schema(c)
        c.execute(
            "UPDATE tg_connections SET saved_memory_hwm=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (int(hwm), owner_id, chain_id or "", conn_id),
        )
        c.commit()
    finally:
        c.close()


def peer_key_of(peer_id, saved: bool = False) -> str:
    if saved or str(peer_id) in ("self", "0"):
        return "self"
    return str(peer_id)


def set_chat_card(owner_id: str, chain_id: str, conn_id: str, peer_key: str, card: str) -> dict:
    text = " ".join(str(card or "").split())[:120]
    if not text:
        raise ValueError("card is required")
    key = str(peer_key or "").strip()[:80]
    if not key:
        raise ValueError("peer is required")
    c = vault._db()
    try:
        ensure_schema(c)
        c.execute(
            """INSERT INTO tg_chat_cards (owner_id, chain_id, conn_id, peer_key, card, updated_at)
               VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(owner_id, chain_id, conn_id, peer_key) DO UPDATE SET
                 card=excluded.card, updated_at=CURRENT_TIMESTAMP""",
            (owner_id, chain_id or "", conn_id, key, text),
        )
        c.commit()
    finally:
        c.close()
    return {"ok": True, "peer_key": key, "card": text}


def get_chat_card(owner_id: str, chain_id: str, conn_id: str, peer_key: str) -> str:
    c = vault._db()
    try:
        ensure_schema(c)
        row = c.execute(
            "SELECT card FROM tg_chat_cards WHERE owner_id=? AND chain_id=? AND conn_id=? AND peer_key=?",
            (owner_id, chain_id or "", conn_id, str(peer_key or "")),
        ).fetchone()
    finally:
        c.close()
    return (row[0] if row else "") or ""


def add_chat_note(owner_id: str, chain_id: str, conn_id: str, peer_key: str, note: str, link: str = "") -> dict:
    text = " ".join(str(note or "").split())[:240]
    if not text:
        raise ValueError("note is required")
    key = str(peer_key or "").strip()[:80]
    if not key:
        raise ValueError("peer is required")
    href = str(link or "").strip()[:300]
    c = vault._db()
    try:
        ensure_schema(c)
        c.execute(
            "INSERT INTO tg_chat_notes (owner_id, chain_id, conn_id, peer_key, note, link) VALUES (?,?,?,?,?,?)",
            (owner_id, chain_id or "", conn_id, key, text, href),
        )
        c.commit()
    finally:
        c.close()
    return {"ok": True, "peer_key": key, "note": text, "link": href}


def list_chat_notes(owner_id: str, chain_id: str, conn_id: str, peer_key: str, limit: int = 3) -> list[dict]:
    cap = max(1, min(int(limit or 3), 3))
    c = vault._db()
    try:
        ensure_schema(c)
        rows = c.execute(
            "SELECT note, link, created_at FROM tg_chat_notes "
            "WHERE owner_id=? AND chain_id=? AND conn_id=? AND peer_key=? ORDER BY id DESC LIMIT ?",
            (owner_id, chain_id or "", conn_id, str(peer_key or ""), cap),
        ).fetchall()
    finally:
        c.close()
    return [{"note": r[0], "link": r[1] or "", "created_at": r[2] or ""} for r in rows]


def chat_context(owner_id: str, chain_id: str, conn_id: str, peer_id, saved: bool = False) -> dict:
    key = peer_key_of(peer_id, saved)
    return {
        "card": get_chat_card(owner_id, chain_id, conn_id, key),
        "notes": list_chat_notes(owner_id, chain_id, conn_id, key, 3),
    }


def insert_allowed_chat(
    owner_id: str,
    chain_id: str,
    conn_id: str,
    peer_id: int,
    *,
    peer_title: str = "",
    peer_username: str = "",
    peer_type: str = "user",
    allow_read: bool = True,
    allow_draft: bool = False,
    added_via: str = "include_new",
    access_hash=None,
) -> None:
    """Add one chat. Does not delete the rest of the list. Sending stays off unless allow_draft is set."""
    c = vault._db()
    try:
        ensure_schema(c)
        c.execute(
            "INSERT OR IGNORE INTO tg_allowed_chats "
            "(owner_id, chain_id, conn_id, peer_id, peer_type, peer_title, peer_username, "
            "folder_id, is_existing_contact, allow_read, allow_draft, added_via, access_hash) "
            "VALUES (?,?,?,?,?,?,?,NULL,0,?,?,?,?)",
            (
                owner_id, chain_id or "", conn_id, int(peer_id), peer_type or "user",
                (peer_title or "")[:120], (peer_username or "").lstrip("@")[:64],
                1 if allow_read else 0, 1 if allow_draft else 0, added_via,
                _hash_or_none(access_hash),
            ),
        )
        c.commit()
    finally:
        c.close()


def find_tg_connection(owner_id: str, chain_id: str = "", conn_id: str = "telegram_personal") -> dict | None:
    """Prefer the chain on the caller's key. If that chain has no row, use the owner's live connection."""
    hit = get_tg_connection(owner_id, chain_id, conn_id)
    if hit:
        return hit
    c = vault._db()
    try:
        ensure_schema(c)
        row = c.execute(
            "SELECT chain_id FROM tg_connections WHERE owner_id=? AND conn_id=? AND status!='revoked' "
            "ORDER BY updated_at DESC LIMIT 1",
            (owner_id, conn_id),
        ).fetchone()
    finally:
        c.close()
    if not row:
        return None
    return get_tg_connection(owner_id, row[0] or "", conn_id)


def unfreeze_account(owner_id: str, chain_id: str = "", conn_id: str = "telegram_personal") -> dict:
    """Admin-only unfreeze of tg_identity_ledger and tg_connections."""
    c = vault._db()
    try:
        ensure_schema(c)
        rows = c.execute(
            "SELECT tg_user_id_hash, chain_id, conn_id FROM tg_connections WHERE owner_id=?"
            + (" AND chain_id=?" if chain_id else ""),
            (owner_id, chain_id) if chain_id else (owner_id,),
        ).fetchall()
        uid_hashes = {r[0] for r in rows}
        # Also check ledger directly by bound_owner_id
        for (uh,) in c.execute(
            "SELECT tg_user_id_hash FROM tg_identity_ledger WHERE bound_owner_id=?", (owner_id,)
        ).fetchall():
            uid_hashes.add(uh)
        for uh in uid_hashes:
            c.execute(
                "UPDATE tg_identity_ledger SET is_frozen=0, frozen_reason='', frozen_at=NULL, updated_at=CURRENT_TIMESTAMP "
                "WHERE tg_user_id_hash=?",
                (uh,),
            )
        n = c.execute(
            "UPDATE tg_connections SET status='active', frozen_reason='', frozen_at=NULL, updated_at=CURRENT_TIMESTAMP "
            "WHERE owner_id=? AND status='frozen'",
            (owner_id,),
        ).rowcount
        c.commit()
    finally:
        c.close()
    return {"ok": True, "owner_id": owner_id, "unfrozen_connections": n, "unfrozen_identities": len(uid_hashes)}


# ─── Whitelist (tg_allowed_chats) ───────────────────────────────────────────

def replace_allowed_chats(
    owner_id: str,
    chain_id: str,
    conn_id: str,
    chats: list[dict],
    *,
    added_via: str = "setup_wizard",
    self_tg_id: int | None = None,
    strict_deny: bool = True,
) -> list[dict]:
    """Replace tg_allowed_chats for a connection. Always enforces DENY_LIST > ALLOW."""
    clean: list[dict] = []
    seen: set[int] = set()
    for ch in chats or []:
        if not isinstance(ch, dict) or ch.get("peer_id") is None:
            continue
        pid = int(ch["peer_id"])
        denied, reason = is_denied_peer(ch, self_tg_id=self_tg_id)
        if denied:
            if strict_deny:
                raise PeerDeniedError(f"Peer {pid} is denied by system security policy ({reason})")
            continue
        if pid in seen:
            continue
        seen.add(pid)
        ptype = str(ch.get("peer_type") or "user").strip().lower()
        if ptype not in ("user", "chat", "channel", "folder"):
            ptype = "user"
        clean.append({
            "peer_id": pid,
            "peer_type": ptype,
            "peer_title": str(ch.get("peer_title") or ch.get("title") or "")[:120],
            "peer_username": str(ch.get("peer_username") or ch.get("username") or "").lstrip("@")[:64],
            "folder_id": int(ch["folder_id"]) if ch.get("folder_id") is not None else None,
            "is_existing_contact": 1 if ch.get("is_existing_contact") else 0,
            "allow_read": 1 if ch.get("allow_read", True) else 0,
            "allow_draft": 1 if ch.get("allow_draft", True) else 0,
            "access_hash": _hash_or_none(ch.get("access_hash")),
        })

    c = vault._db()
    try:
        ensure_schema(c)
        c.execute(
            "DELETE FROM tg_allowed_chats WHERE owner_id=? AND chain_id=? AND conn_id=?",
            (owner_id, chain_id or "", conn_id),
        )
        for item in clean:
            c.execute(
                "INSERT INTO tg_allowed_chats "
                "(owner_id, chain_id, conn_id, peer_id, peer_type, peer_title, peer_username, "
                "folder_id, is_existing_contact, allow_read, allow_draft, added_via, access_hash) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    owner_id, chain_id or "", conn_id, item["peer_id"], item["peer_type"],
                    item["peer_title"], item["peer_username"], item["folder_id"],
                    item["is_existing_contact"], item["allow_read"], item["allow_draft"], added_via,
                    item["access_hash"],
                ),
            )
        c.commit()
    finally:
        c.close()
    return clean


def list_allowed_chats(owner_id: str, chain_id: str, conn_id: str = "telegram_personal") -> list[dict]:
    c = vault._db()
    try:
        ensure_schema(c)
        rows = c.execute(
            "SELECT peer_id, peer_type, peer_title, peer_username, folder_id, is_existing_contact, "
            "allow_read, allow_draft, added_via, created_at, access_hash "
            "FROM tg_allowed_chats WHERE owner_id=? AND chain_id=? AND conn_id=? ORDER BY peer_title, peer_id",
            (owner_id, chain_id or "", conn_id),
        ).fetchall()
    finally:
        c.close()
    return [
        {
            "peer_id": int(r[0]),
            "peer_type": r[1],
            "peer_title": r[2],
            "peer_username": r[3] or "",
            "folder_id": r[4],
            "is_existing_contact": bool(r[5]),
            "allow_read": bool(r[6]),
            "allow_draft": bool(r[7]),
            "added_via": r[8],
            "created_at": r[9],
            "access_hash": r[10],
        }
        for r in rows
    ]


def get_allowed_chat(owner_id: str, chain_id: str, conn_id: str, peer_id: int) -> dict | None:
    c = vault._db()
    try:
        ensure_schema(c)
        r = c.execute(
            "SELECT peer_id, peer_type, peer_title, peer_username, folder_id, is_existing_contact, "
            "allow_read, allow_draft, added_via, access_hash "
            "FROM tg_allowed_chats WHERE owner_id=? AND chain_id=? AND conn_id=? AND peer_id=?",
            (owner_id, chain_id or "", conn_id, int(peer_id)),
        ).fetchone()
    finally:
        c.close()
    if not r:
        return None
    return {
        "peer_id": int(r[0]),
        "peer_type": r[1],
        "peer_title": r[2],
        "peer_username": r[3] or "",
        "folder_id": r[4],
        "is_existing_contact": bool(r[5]),
        "allow_read": bool(r[6]),
        "allow_draft": bool(r[7]),
        "added_via": r[8],
        "access_hash": r[9],
    }


def _hash_or_none(value):
    if value is None or value == "":
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n or None


def public_chat(chat: dict) -> dict:
    """Allowlist row for an agent. The access hash stays on the server."""
    return {k: v for k, v in chat.items() if k != "access_hash"}


def match_allowed_chat(chats: list[dict], query: str):
    """Case-insensitive title or @username. One hit, or (None, candidates)."""
    needle = (query or "").strip()
    if needle.startswith("@"):
        needle = needle[1:]
    key = needle.casefold()
    if not key:
        return None, []
    exact_user = [c for c in chats if (c.get("peer_username") or "").casefold() == key]
    exact_title = [c for c in chats if (c.get("peer_title") or "").casefold() == key]
    if len(exact_user) == 1:
        return exact_user[0], None
    if len(exact_title) == 1 and not exact_user:
        return exact_title[0], None
    exact = exact_user or exact_title
    if len(exact) > 1:
        return None, exact
    partial = [
        c for c in chats
        if key in (c.get("peer_title") or "").casefold() or key in (c.get("peer_username") or "").casefold()
    ]
    if len(partial) == 1:
        return partial[0], None
    return None, partial


def remember_access_hash(owner_id: str, chain_id: str, conn_id: str, peer_id: int, access_hash, peer_type: str = "") -> None:
    h = _hash_or_none(access_hash)
    if h is None:
        return
    c = vault._db()
    try:
        ensure_schema(c)
        if peer_type:
            c.execute(
                "UPDATE tg_allowed_chats SET access_hash=?, peer_type=? "
                "WHERE owner_id=? AND chain_id=? AND conn_id=? AND peer_id=?",
                (h, peer_type, owner_id, chain_id or "", conn_id, int(peer_id)),
            )
        else:
            c.execute(
                "UPDATE tg_allowed_chats SET access_hash=? "
                "WHERE owner_id=? AND chain_id=? AND conn_id=? AND peer_id=?",
                (h, owner_id, chain_id or "", conn_id, int(peer_id)),
            )
        c.commit()
    finally:
        c.close()


# ─── Encrypted Drafts (AES-256-GCM + auto-wipe) ─────────────────────────────

def _draft_aad(owner_id: str, draft_id: str) -> bytes:
    return f"{owner_id}|tg_draft|{draft_id}".encode()


def create_draft(
    *,
    owner_id: str,
    chain_id: str,
    conn_id: str,
    tg_user_id_hash: str,
    peer_id: int,
    peer_title: str,
    is_stranger: bool,
    text: str,
    norm_sha256: str,
    shingle_sig: list[int],
    reply_to_msg_id: int | None = None,
    created_by_agent: str = "",
    file_name: str = "",
    file_ref: str = "",
    now: int | None = None,
) -> dict:
    ts = int(now if now is not None else time.time())
    draft_id = "tgd_" + secrets.token_hex(8)
    confirm_token = secrets.token_urlsafe(24)
    nonce = secrets.token_bytes(12)
    ct = vault._cipher().encrypt(nonce, text.encode("utf-8"), _draft_aad(owner_id, draft_id))
    expires_at = ts + DRAFT_TTL_S
    sig_json = json.dumps(shingle_sig)

    c = vault._db()
    try:
        ensure_schema(c)
        c.execute(
            "INSERT INTO tg_drafts "
            "(draft_id, owner_id, chain_id, conn_id, tg_user_id_hash, peer_id, peer_title, is_stranger, "
            "reply_to_msg_id, text_nonce, text_ct, norm_sha256, shingle_sig, confirm_token_hash, "
            "status, created_by_agent, created_at, expires_at, file_name, file_ref) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending_confirm',?,?,?,?,?)",
            (
                draft_id, owner_id, chain_id or "", conn_id, tg_user_id_hash,
                int(peer_id), (peer_title or "")[:120], 1 if is_stranger else 0,
                int(reply_to_msg_id) if reply_to_msg_id is not None else None,
                nonce, ct, norm_sha256, sig_json, _th(confirm_token),
                (created_by_agent or "")[:80], ts, expires_at,
                (file_name or "")[:120], file_ref or "",
            ),
        )
        audit(
            owner_id, chain_id, "draft_create",
            tg_user_id_hash=tg_user_id_hash,
            peer_id=int(peer_id),
            is_stranger=1 if is_stranger else 0,
            norm_sha256=norm_sha256,
            shingle_sig=sig_json,
            ok=True,
            conn=c,
            now=ts,
        )
        c.commit()
    finally:
        c.close()

    confirm_url = f"{PUBLIC_BASE}/v/tg/confirm/{confirm_token}"
    meta = {
        "ok": True,
        "draft_id": draft_id,
        "status": "pending_confirm",
        "peer_id": int(peer_id),
        "peer_title": peer_title or "",
        "expires_in_s": DRAFT_TTL_S,
        "confirm_url": confirm_url,
        "next": "Show confirm_url to the user. The message will NOT be sent until the user clicks Send on the confirmation page.",
    }
    if file_name:
        meta["file_name"] = file_name
    notify_draft_ready(owner_id, meta)
    return meta


def _decrypt_draft_row(row) -> dict:
    draft_id, owner_id, chain_id, conn_id, uid_hash, peer_id, peer_title, is_stranger, reply_to, nonce, ct, norm_h, sig, status, created_at, expires_at, confirmed_via, sent_at, tg_msg_id = row[:19]
    file_name = row[19] if len(row) > 19 else ""
    file_ref = row[20] if len(row) > 20 else ""
    text = ""
    if nonce is not None and ct is not None:
        text = vault._cipher().decrypt(nonce, ct, _draft_aad(owner_id, draft_id)).decode("utf-8")
    saved = int(peer_id) == 0 and (peer_title or "") == "Saved Messages"
    return {
        "draft_id": draft_id,
        "owner_id": owner_id,
        "chain_id": chain_id,
        "conn_id": conn_id,
        "tg_user_id_hash": uid_hash,
        "peer_id": int(peer_id),
        "peer_title": peer_title or "",
        "is_stranger": bool(is_stranger),
        "reply_to_msg_id": reply_to,
        "text": text,
        "norm_sha256": norm_h,
        "shingle_sig": sig,
        "status": status,
        "created_at": int(created_at),
        "expires_at": int(expires_at),
        "confirmed_via": confirmed_via or "",
        "sent_at": sent_at,
        "tg_msg_id": tg_msg_id,
        "file_name": file_name or "",
        "file_ref": file_ref or "",
        "saved": saved,
    }


_DRAFT_COLS = (
    "draft_id, owner_id, chain_id, conn_id, tg_user_id_hash, peer_id, peer_title, is_stranger, "
    "reply_to_msg_id, text_nonce, text_ct, norm_sha256, shingle_sig, status, created_at, expires_at, "
    "confirmed_via, sent_at, tg_msg_id, file_name, file_ref"
)


def peek_draft_by_confirm_token(confirm_token: str, now: int | None = None) -> dict | None:
    if not confirm_token:
        return None
    ts = int(now if now is not None else time.time())
    c = vault._db()
    try:
        ensure_schema(c)
        row = c.execute(
            f"SELECT {_DRAFT_COLS} FROM tg_drafts WHERE confirm_token_hash=?",
            (_th(confirm_token),),
        ).fetchone()
    finally:
        c.close()
    if not row:
        return None
    d = _decrypt_draft_row(row)
    if d["status"] != "pending_confirm" or ts > d["expires_at"]:
        return None
    return d


def get_draft(draft_id: str, owner_id: str | None = None) -> dict | None:
    c = vault._db()
    try:
        ensure_schema(c)
        if owner_id:
            row = c.execute(
                f"SELECT {_DRAFT_COLS} FROM tg_drafts WHERE draft_id=? AND owner_id=?",
                (draft_id, owner_id),
            ).fetchone()
        else:
            row = c.execute(
                f"SELECT {_DRAFT_COLS} FROM tg_drafts WHERE draft_id=?",
                (draft_id,),
            ).fetchone()
    finally:
        c.close()
    return _decrypt_draft_row(row) if row else None


def list_pending_drafts(owner_id: str, chain_id: str, now: int | None = None, include_text: bool = True) -> list[dict]:
    ts = int(now if now is not None else time.time())
    c = vault._db()
    try:
        ensure_schema(c)
        rows = c.execute(
            f"SELECT {_DRAFT_COLS} FROM tg_drafts "
            "WHERE owner_id=? AND chain_id=? AND status='pending_confirm' AND expires_at>=? "
            "ORDER BY created_at DESC LIMIT 50",
            (owner_id, chain_id or "", ts),
        ).fetchall()
    finally:
        c.close()
    out = []
    for r in rows:
        d = _decrypt_draft_row(r)
        item = {
            "draft_id": d["draft_id"],
            "peer_id": d["peer_id"],
            "peer_title": d["peer_title"],
            "is_stranger": d["is_stranger"],
            "reply_to_msg_id": d["reply_to_msg_id"],
            "status": d["status"],
            "created_at": d["created_at"],
            "expires_at": d["expires_at"],
        }
        if include_text:
            item["text"] = d["text"]
        out.append(item)
    return out


def claim_draft_for_sending(draft_id: str, confirmed_via: str, now: int | None = None) -> bool:
    """Atomic CAS transition pending_confirm -> sending (prevents double-send)."""
    ts = int(now if now is not None else time.time())
    c = vault._db()
    try:
        ensure_schema(c)
        n = c.execute(
            "UPDATE tg_drafts SET status='sending', confirmed_at=CURRENT_TIMESTAMP, confirmed_via=? "
            "WHERE draft_id=? AND status='pending_confirm' AND expires_at>=?",
            (confirmed_via, draft_id, ts),
        ).rowcount
        c.commit()
        return n == 1
    finally:
        c.close()


def finalize_draft_sent(draft_id: str, tg_msg_id: int | None, now: int | None = None) -> None:
    """Wipe draft ciphertext immediately after send and mark status='sent'."""
    ts = int(now if now is not None else time.time())
    c = vault._db()
    try:
        ensure_schema(c)
        c.execute(
            "UPDATE tg_drafts SET status='sent', text_ct=NULL, text_nonce=NULL, sent_at=?, tg_msg_id=? "
            "WHERE draft_id=?",
            (ts, int(tg_msg_id) if tg_msg_id is not None else None, draft_id),
        )
        c.commit()
    finally:
        c.close()


def cancel_draft(draft_id: str, owner_id: str | None = None, status: str = "cancelled") -> bool:
    c = vault._db()
    try:
        ensure_schema(c)
        if owner_id:
            n = c.execute(
                "UPDATE tg_drafts SET status=?, text_ct=NULL, text_nonce=NULL "
                "WHERE draft_id=? AND owner_id=? AND status IN ('pending_confirm', 'sending')",
                (status, draft_id, owner_id),
            ).rowcount
        else:
            n = c.execute(
                "UPDATE tg_drafts SET status=?, text_ct=NULL, text_nonce=NULL "
                "WHERE draft_id=? AND status IN ('pending_confirm', 'sending')",
                (status, draft_id),
            ).rowcount
        c.commit()
        return n > 0
    finally:
        c.close()


def cancel_all_pending_drafts(owner_id: str, chain_id: str | None = None, conn_id: str | None = None, status: str = "cancelled", conn=None) -> int:
    own = conn is None
    c = conn or vault._db()
    try:
        ensure_schema(c)
        q = "UPDATE tg_drafts SET status=?, text_ct=NULL, text_nonce=NULL WHERE owner_id=? AND status IN ('pending_confirm', 'sending')"
        params: list = [status, owner_id]
        if chain_id is not None:
            q += " AND chain_id=?"
            params.append(chain_id)
        if conn_id is not None:
            q += " AND conn_id=?"
            params.append(conn_id)
        n = c.execute(q, params).rowcount
        if own:
            c.commit()
        return n
    finally:
        if own:
            c.close()


# ─── Audit Log ──────────────────────────────────────────────────────────────

def audit(
    owner_id: str,
    chain_id: str,
    action: str,
    *,
    tg_user_id_hash: str = "",
    peer_id: int | None = None,
    is_stranger: int = 0,
    norm_sha256: str = "",
    shingle_sig: str = "",
    ok: bool = True,
    reason: str = "",
    conn=None,
    now: int | None = None,
) -> None:
    own = conn is None
    c = conn or vault._db()
    ts = int(now if now is not None else time.time())
    try:
        ensure_schema(c)
        c.execute(
            "INSERT INTO tg_audit_log "
            "(ts_epoch, owner_id, chain_id, tg_user_id_hash, action, peer_id, is_stranger, "
            "norm_sha256, shingle_sig, ok, reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                ts, owner_id, chain_id or "", tg_user_id_hash or "",
                action, int(peer_id) if peer_id is not None else None,
                1 if is_stranger else 0, norm_sha256 or "", shingle_sig or "",
                1 if ok else 0, (reason or "")[:200],
            ),
        )
        if own:
            c.commit()
    finally:
        if own:
            c.close()


# ─── Emergency Revoke Tokens ────────────────────────────────────────────────

def create_emergency_token(owner_id: str, chain_id: str, conn_id: str = "telegram_personal", ttl_s: int = 86400) -> str:
    token = secrets.token_urlsafe(24)
    exp = int(time.time()) + int(ttl_s)
    c = vault._db()
    try:
        ensure_schema(c)
        c.execute(
            "INSERT INTO tg_emergency_tokens (token_hash, owner_id, chain_id, conn_id, purpose, expires_at, used) "
            "VALUES (?,?,?,?,'revoke',?,0)",
            (_th(token), owner_id, chain_id or "", conn_id, exp),
        )
        c.commit()
    finally:
        c.close()
    return token


def consume_emergency_token(token: str) -> dict | None:
    if not token:
        return None
    now = int(time.time())
    th = _th(token)
    c = vault._db()
    try:
        ensure_schema(c)
        row = c.execute(
            "SELECT owner_id, chain_id, conn_id, expires_at, used FROM tg_emergency_tokens WHERE token_hash=?",
            (th,),
        ).fetchone()
        if not row or row[4] or now > int(row[3]):
            return None
        n = c.execute(
            "UPDATE tg_emergency_tokens SET used=1 WHERE token_hash=? AND used=0",
            (th,),
        ).rowcount
        c.commit()
        if n != 1:
            return None
        return {"owner_id": row[0], "chain_id": row[1], "conn_id": row[2]}
    finally:
        c.close()
