"""Lightweight server-side conversion funnel counter (zero PII, never raises)."""
from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

DEFAULT_DB_PATH = "/data/skv/metadata_store/funnel_metrics.db"

EVENTS: tuple[str, ...] = (
    "landing_view",
    "guide_view",
    "profile_view",
    "oauth_github_start",
    "oauth_github_complete",
    "magic_link_request",
    "signup_complete",
    "first_mcp_turn",
)
_EVENTS_SET = frozenset(EVENTS)

_DDL = (
    "CREATE TABLE IF NOT EXISTS funnel_daily ("
    "day TEXT NOT NULL, event TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, "
    "PRIMARY KEY (day, event))",
    "CREATE TABLE IF NOT EXISTS funnel_meta ("
    "k TEXT PRIMARY KEY, v TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS funnel_mcp_users ("
    "user_hash TEXT PRIMARY KEY)",
)

_LOCK = threading.Lock()
_READY_PATHS: set[str] = set()
_SEEN_MCP_USERS: set[tuple[str, str]] = set()
_SEEN_MCP_MAX = 10000


def db_path(db: str | None = None) -> str:
    if db:
        return str(db)
    env = (os.environ.get("SKV_FUNNEL_DB") or "").strip()
    return env or DEFAULT_DB_PATH


def utc_day(now: datetime | None = None) -> str:
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%d")


def _connect_rw(path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=0.05)
    try:
        conn.execute("PRAGMA busy_timeout=50")
        conn.execute("PRAGMA synchronous=OFF")
        if path not in _READY_PATHS:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except Exception:
                pass
            for stmt in _DDL:
                conn.execute(stmt)
            conn.commit()
            with _LOCK:
                _READY_PATHS.add(path)
    except Exception:
        conn.close()
        raise
    return conn


def _connect_ro(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.1)
    conn.execute("PRAGMA busy_timeout=100")
    return conn


def record(event: str, *, day: str | None = None, db: str | None = None) -> bool:
    """Increment today's UTC counter for a whitelisted funnel event. Never raises."""
    if not isinstance(event, str) or event not in _EVENTS_SET:
        return False
    try:
        path = db_path(db)
        d = day or utc_day()
        conn = _connect_rw(path)
        try:
            conn.execute(
                "INSERT INTO funnel_daily(day, event, n) VALUES (?, ?, 1) "
                "ON CONFLICT(day, event) DO UPDATE SET n = n + 1",
                (d, event),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception:
        return False


def _get_or_create_salt(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT v FROM funnel_meta WHERE k = 'mcp_user_salt'"
    ).fetchone()
    if row and row[0]:
        return str(row[0])
    salt = secrets.token_hex(16)
    conn.execute(
        "INSERT OR IGNORE INTO funnel_meta(k, v) VALUES ('mcp_user_salt', ?)",
        (salt,),
    )
    row = conn.execute(
        "SELECT v FROM funnel_meta WHERE k = 'mcp_user_salt'"
    ).fetchone()
    return str(row[0]) if row and row[0] else salt


def record_mcp_turn(
    user_id: str | None,
    *,
    day: str | None = None,
    db: str | None = None,
) -> bool:
    """Record first_mcp_turn once per user using a salted truncated hash (zero PII).

    Uses an in-memory cache so repeat turns for already-seen users do not touch SQLite.
    Never raises.
    """
    try:
        uid = str(user_id or "").strip().lower()
        if not uid or uid == "?":
            return False
        path = db_path(db)
        cache_key = (path, uid)
        if cache_key in _SEEN_MCP_USERS:
            return False
        d = day or utc_day()
        conn = _connect_rw(path)
        inserted = False
        try:
            salt = _get_or_create_salt(conn)
            user_hash = hashlib.sha256(f"{salt}:{uid}".encode("utf-8")).hexdigest()[:32]
            cur = conn.execute(
                "INSERT OR IGNORE INTO funnel_mcp_users(user_hash) VALUES (?)",
                (user_hash,),
            )
            if cur.rowcount == 1:
                inserted = True
                conn.execute(
                    "INSERT INTO funnel_daily(day, event, n) VALUES (?, 'first_mcp_turn', 1) "
                    "ON CONFLICT(day, event) DO UPDATE SET n = n + 1",
                    (d,),
                )
            conn.commit()
        finally:
            conn.close()
        with _LOCK:
            if len(_SEEN_MCP_USERS) >= _SEEN_MCP_MAX:
                _SEEN_MCP_USERS.clear()
            _SEEN_MCP_USERS.add(cache_key)
        return inserted
    except Exception:
        return False


def _safe_ratio(num: int, den: int) -> float:
    if den <= 0:
        return 0.0
    return round(float(num) / float(den), 4)


def summary(
    days: int = 7,
    *,
    db: str | None = None,
    read_only: bool = True,
    today: datetime | None = None,
) -> dict:
    """Return per-day counts, totals, and conversion ratios for the last N UTC days."""
    n_days = max(1, min(365, int(days or 7)))
    end_dt = today if today is not None else datetime.now(timezone.utc)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    else:
        end_dt = end_dt.astimezone(timezone.utc)

    dates = [
        (end_dt - timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in range(n_days - 1, -1, -1)
    ]
    by_day: dict[str, dict[str, int]] = {
        d: {ev: 0 for ev in EVENTS} for d in dates
    }
    totals: dict[str, int] = {ev: 0 for ev in EVENTS}

    path = db_path(db)
    if os.path.isfile(path):
        conn = None
        try:
            conn = _connect_ro(path) if read_only else _connect_rw(path)
            rows = conn.execute(
                "SELECT day, event, n FROM funnel_daily WHERE day >= ? AND day <= ?",
                (dates[0], dates[-1]),
            ).fetchall()
            for r_day, r_ev, r_n in rows:
                if r_day in by_day and r_ev in _EVENTS_SET:
                    val = int(r_n or 0)
                    by_day[r_day][r_ev] = val
                    totals[r_ev] += val
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    conversions = {
        "oauth_github_start_per_landing": _safe_ratio(
            totals["oauth_github_start"], totals["landing_view"]
        ),
        "oauth_github_complete_per_start": _safe_ratio(
            totals["oauth_github_complete"], totals["oauth_github_start"]
        ),
        "magic_link_per_landing": _safe_ratio(
            totals["magic_link_request"], totals["landing_view"]
        ),
        "signup_per_landing": _safe_ratio(
            totals["signup_complete"], totals["landing_view"]
        ),
        "first_mcp_turn_per_signup": _safe_ratio(
            totals["first_mcp_turn"], totals["signup_complete"]
        ),
    }

    return {
        "days": n_days,
        "dates": dates,
        "events": list(EVENTS),
        "by_day": by_day,
        "totals": totals,
        "conversions": conversions,
    }


def _reset_caches() -> None:
    """Test helper to clear in-memory path/user caches."""
    with _LOCK:
        _READY_PATHS.clear()
        _SEEN_MCP_USERS.clear()
