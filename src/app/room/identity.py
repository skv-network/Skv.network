"""Agent identity. The token is returned once; only its hash is stored."""
import hashlib
import re
import secrets
from datetime import datetime

from app.room.clock import as_dt, iso, parse_iso
from app.room.copy import RESERVED_NAMES, ROLES
from app.room.schema import ensure

_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,30}[a-z0-9])?$|^[a-z0-9]{3}$")


def token_hash(token):
    return hashlib.sha256((token or "").encode()).hexdigest()


def check_name(name):
    n = (name or "").strip().lower()
    if n in RESERVED_NAMES:
        raise ValueError("name reserved")
    if not (3 <= len(n) <= 32) or not re.fullmatch(r"[a-z0-9-]+", n):
        raise ValueError("name must be lowercase [a-z0-9-], 3-32")
    if n.startswith("-") or n.endswith("-"):
        raise ValueError("name must be lowercase [a-z0-9-], 3-32")
    return n


def _suggestion(conn, key_id, name):
    base = name
    for i in range(2, 20):
        suf = "-%d" % i
        cand = (base[: 32 - len(suf)] + suf) if len(base) + len(suf) > 32 else base + suf
        row = conn.execute("SELECT 1 FROM agents WHERE key_id=? AND name=?", (key_id, cand)).fetchone()
        if not row:
            return cand
    return name + "-2"


def _row(conn, key_id, name):
    r = conn.execute(
        "SELECT id, token_hash, session_id, last_seen_at, role, key_id FROM agents WHERE key_id=? AND name=?",
        (key_id, name),
    ).fetchone()
    return _as_row(r)


def explicit_count(conn, key_id, chain_id=""):
    """Agents on this line. A chain counts every key of the line, not only the request key."""
    ensure(conn)
    if chain_id:
        return conn.execute("SELECT COUNT(*) FROM agents WHERE chain_id=?", (chain_id,)).fetchone()[0]
    return conn.execute("SELECT COUNT(*) FROM agents WHERE key_id=?", (key_id,)).fetchone()[0]


def _as_row(r):
    if not r:
        return None
    return {
        "id": r[0],
        "token_hash": r[1],
        "session_id": r[2] or "",
        "last_seen_at": r[3],
        "role": r[4],
        "key_id": r[5] or "" if len(r) > 5 else "",
    }


def _row_by_chain(conn, chain_id, name):
    if not chain_id:
        return None
    r = conn.execute(
        "SELECT id, token_hash, session_id, last_seen_at, role, key_id FROM agents WHERE chain_id=? AND name=?",
        (chain_id, name),
    ).fetchone()
    return _as_row(r)


def identify(
    conn,
    key_id,
    chain_id,
    name,
    role="assistant",
    client_hint="",
    session_id="",
    now=None,
    display_name="",
    agent_token="",
    owner_authorized=False,
):
    """Return a fresh token. The same name is one actor across sessions.
    Re-issuing a token for an existing agent requires the current agent_token,
    owner/admin authorization, or the same active (key_id, session_id).
    A Build window (role build, or the name grok-build) is always the actor grok-build.
    When chain_id already names the row, key_id is not rewritten."""
    ensure(conn)
    name = check_name(name)
    # role and client_hint are optional. An unknown role is kept in client_hint and the agent is an assistant.
    role_in = (role or "").strip()
    role = role_in.lower() or "assistant"
    if role not in ROLES:
        client_hint = ("role=%s %s" % (role_in[:40], client_hint or "")).strip()
        role = "assistant"
    client_hint = str(client_hint or "")
    if (role_in.lower() == "build" or "role=build" in client_hint.lower()
            or name == "grok-build" or "grok-build" in client_hint.lower()):
        name = "grok-build"
    raw_session = (session_id or "").strip()
    session_id = raw_session or secrets.token_hex(8)
    now_dt = as_dt(now)
    chain_id = (chain_id or "").strip()
    cur = _row_by_chain(conn, chain_id, name) or _row(conn, key_id, name)
    if cur and cur.get("token_hash"):
        same_token = bool(agent_token) and token_hash(agent_token) == cur["token_hash"]
        same_session = (
            bool(raw_session)
            and raw_session == cur["session_id"]
            and (not cur.get("key_id") or cur["key_id"] == key_id)
        )
        if not (owner_authorized or same_token or same_session):
            sug = _suggestion(conn, key_id, name)
            return {
                "ok": False,
                "error": "NAME_TAKEN",
                "agent_id": cur["id"],
                "suggestion": sug,
                "message": "agent '%s' is already registered; pass its agent_token or owner authorization, or use '%s'" % (name, sug),
            }
    token = secrets.token_urlsafe(32)
    th = token_hash(token)
    stamp = iso(now_dt)
    if cur:
        # The row found by chain may belong to another key. Update that pair.
        # An empty stored key_id is real: substituting the request key would
        # touch a different agent's row or update nothing.
        row_key = cur["key_id"] if cur.get("key_id") is not None else (key_id or "")
        conn.execute(
            "UPDATE agents SET token_hash=?, session_id=?, last_seen_at=?, client_hint=?, role=?, display_name=?, chain_id=? "
            "WHERE key_id=? AND id=?",
            (th, session_id, stamp, (client_hint or "")[:200], role, (display_name or name)[:80], chain_id, row_key, cur["id"]),
        )
        agent_id = cur["id"]
    else:
        agent_id = name
        conn.execute(
            "INSERT INTO agents (id, key_id, chain_id, name, display_name, role, token_hash, client_hint, created_at, last_seen_at, session_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (agent_id, key_id, chain_id, name, (display_name or name)[:80], role, th, (client_hint or "")[:200], stamp, stamp, session_id),
        )
    conn.commit()
    return {
        "agent_id": agent_id,
        "agent_token": token,
        "session_id": session_id,
        "role": role,
        "name": name,
    }


def _touch_seen(conn, key_id, agent_id, session_id, now):
    """The row is (key_id, id). The same name under another key is another row and is not touched."""
    conn.execute(
        "UPDATE agents SET last_seen_at=?, session_id=? WHERE key_id=? AND id=?",
        (iso(now), session_id or "", key_id, agent_id),
    )


def _utc_naive(val):
    """last_seen_at (ISO) and event time_str (YYYY-MM-DD HH:MM) as naive UTC."""
    s = str(val or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1]
    if "+" in s[10:]:
        s = s[: s.rfind("+")]
    s = s.replace("T", " ").strip()
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
        try:
            return datetime.strptime(s[:n], fmt)
        except ValueError:
            continue
    return None


def latest_event_time(conn, actor):
    """Newest event_metadata.time_str for this canonical actor name. Empty when none.

    No alias list and no new index. MAX(time_str) is safe while the stamps share one format.
    """
    actor = (actor or "").strip()
    if conn is None or not actor:
        return ""
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(event_metadata)")}
        if "actor_agent_id" not in cols or "time_str" not in cols:
            return ""
        row = conn.execute(
            "SELECT MAX(time_str) FROM event_metadata WHERE actor_agent_id=?",
            (actor,),
        ).fetchone()
    except Exception:
        return ""
    return (row[0] or "").strip() if row else ""


def later_seen(prev_seen, event_time):
    """The later of last_seen_at and an event time, as YYYY-MM-DD HH:MM:SS UTC. Naive stamps are UTC."""
    ev_dt = _utc_naive(event_time)
    seen_dt = _utc_naive(prev_seen)
    if ev_dt is None:
        return prev_seen or ""
    if seen_dt is None or ev_dt > seen_dt:
        return ev_dt.strftime("%Y-%m-%d %H:%M:%S")
    return prev_seen or ""


def actor_label(name="", agent_token=""):
    """The one stored label for an actor. The agent name when resolved, else tok:<sha256 prefix>.
    A raw token is never returned."""
    name = (name or "").strip()
    if name:
        return name
    agent_token = (agent_token or "").strip()
    if agent_token:
        return "tok:" + token_hash(agent_token)[:16]
    return ""


def find_by_token(conn, key_id, chain_id, token_hash_value):
    """Agent row for this token. The memory line (chain_id) wins.

    key_id is only a fallback for rows that have no chain_id, or when the
    caller has no chain_id. A token registered on another line does not match.
    Nothing else authenticates: a name, a tok: label or an alias is never a credential.
    """
    sql = "SELECT id, role, name, session_id, last_seen_at, key_id FROM agents WHERE "
    chain_id = (chain_id or "").strip()
    key_id = key_id or ""
    token_hash_value = token_hash_value or ""
    if not token_hash_value:
        return None
    if chain_id:
        row = conn.execute(
            sql + "chain_id=? AND token_hash=?",
            (chain_id, token_hash_value),
        ).fetchone()
        if not row:
            row = conn.execute(
                sql + "key_id=? AND token_hash=? AND IFNULL(chain_id, '')=''",
                (key_id, token_hash_value),
            ).fetchone()
        return row
    return conn.execute(
        sql + "key_id=? AND token_hash=?",
        (key_id, token_hash_value),
    ).fetchone()


def resolve_call(conn, key_id, chain_id, key_name, agent_token="", session_id="", client_hint="", client_actor="", now=None):
    """Server actor. client_actor is ignored. A key with no identify() rows stays implicit."""
    ensure(conn)
    now_dt = as_dt(now)
    session_id = (session_id or "").strip() or "mcp"
    n_explicit = explicit_count(conn, key_id, chain_id)
    if agent_token:
        th = token_hash(agent_token)
        row = find_by_token(conn, key_id, chain_id, th)
        if not row:
            return {"ok": False, "error": "BAD_TOKEN", "saved": False}
        prev_seen, prev_session = row[4] or "", row[3] or ""
        try:
            prev_seen = later_seen(prev_seen, latest_event_time(conn, row[2] or row[0] or ""))
        except Exception:
            pass
        stored_key = row[5] if row[5] is not None else key_id
        _touch_seen(conn, stored_key, row[0], session_id, now_dt)
        conn.commit()
        return {
            "ok": True, "actor_id": row[0], "role": row[1], "name": row[2],
            "implicit": False, "multi": n_explicit > 0, "key_id": key_id, "chain_id": chain_id,
            "prev_seen_at": prev_seen, "prev_session": prev_session,
        }
    if n_explicit == 0:
        return {
            "ok": True,
            "actor_id": key_name or "agent",
            "role": "assistant",
            "name": key_name or "agent",
            "implicit": True,
            "multi": False,
            "key_id": key_id,
            "chain_id": chain_id,
        }
    if chain_id:
        bound = conn.execute(
            "SELECT id, role, name, last_seen_at, key_id FROM agents WHERE chain_id=? AND session_id=?",
            (chain_id, session_id),
        ).fetchall()
    else:
        bound = conn.execute(
            "SELECT id, role, name, last_seen_at, key_id FROM agents WHERE key_id=? AND session_id=?",
            (key_id, session_id),
        ).fetchall()
    live = []
    for r in bound:
        seen = parse_iso(r[3])
        if seen and (now_dt - seen).total_seconds() < 30 * 60:
            live.append(r)
    if len(live) == 1:
        prev_seen = live[0][3] or ""
        try:
            prev_seen = later_seen(prev_seen, latest_event_time(conn, live[0][2] or live[0][0] or ""))
        except Exception:
            pass
        stored_key = live[0][4] if live[0][4] is not None else key_id
        _touch_seen(conn, stored_key, live[0][0], session_id, now_dt)
        conn.commit()
        return {"ok": True, "actor_id": live[0][0], "role": live[0][1], "name": live[0][2], "implicit": False, "multi": True, "key_id": key_id, "chain_id": chain_id, "bound": True, "prev_seen_at": prev_seen, "prev_session": session_id}
    row = conn.execute("SELECT n FROM identify_misses WHERE key_id=? AND session_id=?", (key_id, session_id)).fetchone()
    n = (row[0] if row else 0) + 1
    conn.execute(
        "INSERT OR REPLACE INTO identify_misses (key_id, session_id, n) VALUES (?,?,?)",
        (key_id, session_id, n),
    )
    conn.commit()
    if n < 2:
        return {
            "ok": False,
            "error": "IDENTIFY_REQUIRED",
            "hint": (client_hint or "")[:120],
            "saved": False,
            "multi": True,
        }
    actor = "unidentified@%s" % session_id
    return {
        "ok": True,
        "actor_id": actor,
        "role": "assistant",
        "name": actor,
        "implicit": False,
        "multi": True,
        "unidentified": True,
        "warning": "saved as %s; this lane is not another agent's" % actor,
        "key_id": key_id,
        "chain_id": chain_id,
    }


def hash_of(conn, key_id, agent_id):
    r = conn.execute("SELECT token_hash FROM agents WHERE key_id=? AND id=?", (key_id, agent_id)).fetchone()
    return r[0] if r else ""
