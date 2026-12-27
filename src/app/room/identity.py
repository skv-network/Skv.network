"""Agent identity. The token is returned once; only its hash is stored."""
import hashlib
import re
import secrets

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
        conn.execute(
            "UPDATE agents SET token_hash=?, session_id=?, last_seen_at=?, client_hint=?, role=?, display_name=?, chain_id=? "
            "WHERE id=?",
            (th, session_id, stamp, (client_hint or "")[:200], role, (display_name or name)[:80], chain_id, cur["id"]),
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
    """key_id is unused. The row is the actor; chain_id already binds it across keys."""
    conn.execute(
        "UPDATE agents SET last_seen_at=?, session_id=? WHERE id=?",
        (iso(now), session_id or "", agent_id),
    )


def ensure_actor_alias(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS actor_alias ("
        "label TEXT PRIMARY KEY, actor_id TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT '')"
    )


def bind_actor_alias(conn, label, actor_id, commit=True):
    """Remember tok:<hash prefix> -> stable agent name. Does not touch letters."""
    label = (label or "").strip()
    actor_id = (actor_id or "").strip()
    if not label or not actor_id or label == actor_id:
        return
    ensure_actor_alias(conn)
    conn.execute(
        "INSERT INTO actor_alias (label, actor_id, updated_at) VALUES (?,?,datetime('now')) "
        "ON CONFLICT(label) DO UPDATE SET actor_id=excluded.actor_id, updated_at=excluded.updated_at",
        (label, actor_id),
    )
    if commit:
        conn.commit()


def lookup_actor_alias(conn, label):
    label = (label or "").strip()
    if not label or conn is None:
        return ""
    try:
        ensure_actor_alias(conn)
        row = conn.execute(
            "SELECT actor_id FROM actor_alias WHERE label=?",
            (label,),
        ).fetchone()
    except Exception:
        return ""
    return (row[0] or "").strip() if row else ""


def alias_labels(conn, actor):
    """Name and tok: labels that are one actor, both directions. The name itself is always included."""
    actor = (actor or "").strip()
    out = []

    def add(value):
        value = (value or "").strip()
        if value and value not in out:
            out.append(value)

    add(actor)
    if conn is None or not actor:
        return out
    try:
        ensure_actor_alias(conn)
        named = lookup_actor_alias(conn, actor) if actor.startswith("tok:") else ""
        add(named)
        owner = named or actor
        for (lab,) in conn.execute(
            "SELECT label FROM actor_alias WHERE actor_id=?",
            (owner,),
        ):
            add(lab)
        if named:
            for (lab,) in conn.execute(
                "SELECT label FROM actor_alias WHERE actor_id=?",
                (named,),
            ):
                add(lab)
    except Exception:
        return out
    return out


def same_actor(conn, left, right):
    """True when both strings are the same agent, including a tok: label bound to the name."""
    left = (left or "").strip()
    right = (right or "").strip()
    if not left or not right:
        return False
    if left == right:
        return True
    return right in alias_labels(conn, left) or left in alias_labels(conn, right)


def latest_actor_time(conn, actor):
    """Newest event_metadata.time_str for this actor or any alias. Empty when none."""
    labels = alias_labels(conn, actor)
    if conn is None or not labels:
        return ""
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(event_metadata)")}
        if "actor_agent_id" not in cols or "time_str" not in cols:
            return ""
        marks = ",".join("?" * len(labels))
        row = conn.execute(
            "SELECT MAX(time_str) FROM event_metadata WHERE actor_agent_id IN (%s)" % marks,
            tuple(labels),
        ).fetchone()
    except Exception:
        return ""
    return (row[0] or "").strip() if row else ""


def _agent_row_for_alias(conn, label, chain_id=""):
    name = lookup_actor_alias(conn, label)
    if not name:
        return None
    sql = "SELECT id, role, name, session_id, last_seen_at, key_id FROM agents WHERE (id=? OR name=?)"
    chain_id = (chain_id or "").strip()
    if chain_id:
        row = conn.execute(
            sql + " AND chain_id=? ORDER BY rowid DESC LIMIT 1",
            (name, name, chain_id),
        ).fetchone()
        if row:
            return row
    return conn.execute(
        sql + " ORDER BY rowid DESC LIMIT 1",
        (name, name),
    ).fetchone()


def find_by_token(conn, key_id, chain_id, token_hash_value):
    """Agent row for this token. The memory line (chain_id) wins.

    key_id is only a fallback for rows that have no chain_id, or when the
    caller has no chain_id. A token registered on another line does not match.
    An explicit actor_alias row (tok:<sha256 prefix> -> name) does match:
    that label was bound on purpose, including when the live token was never stored.
    """
    sql = "SELECT id, role, name, session_id, last_seen_at, key_id FROM agents WHERE "
    chain_id = (chain_id or "").strip()
    key_id = key_id or ""
    token_hash_value = token_hash_value or ""
    row = None
    if token_hash_value and chain_id:
        row = conn.execute(
            sql + "chain_id=? AND token_hash=?",
            (chain_id, token_hash_value),
        ).fetchone()
        if not row:
            row = conn.execute(
                sql + "key_id=? AND token_hash=? AND IFNULL(chain_id, '')=''",
                (key_id, token_hash_value),
            ).fetchone()
    elif token_hash_value:
        row = conn.execute(
            sql + "key_id=? AND token_hash=?",
            (key_id, token_hash_value),
        ).fetchone()
    if row:
        return row
    if not token_hash_value:
        return None
    return _agent_row_for_alias(conn, "tok:" + token_hash_value[:16], chain_id)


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
        direct = None
        try:
            if chain_id:
                direct = conn.execute(
                    "SELECT 1 FROM agents WHERE chain_id=? AND token_hash=?",
                    (chain_id, th),
                ).fetchone()
            if not direct and key_id:
                direct = conn.execute(
                    "SELECT 1 FROM agents WHERE key_id=? AND token_hash=? AND IFNULL(chain_id, '')=''",
                    (key_id, th),
                ).fetchone()
        except Exception:
            direct = None
        via_alias = direct is None
        try:
            bind_actor_alias(conn, "tok:" + th[:16], row[0] or row[2] or "", commit=False)
        except Exception:
            pass
        prev_seen, prev_session = row[4] or "", row[3] or ""
        try:
            ev_at = latest_actor_time(conn, row[0] or row[2] or "")
            if ev_at and ev_at > prev_seen:
                prev_seen = ev_at
        except Exception:
            pass
        _touch_seen(conn, row[5] or key_id, row[0], session_id, now_dt)
        conn.commit()
        labels = alias_labels(conn, row[0] or row[2] or "")
        return {
            "ok": True, "actor_id": row[0], "role": row[1], "name": row[2],
            "implicit": False, "multi": n_explicit > 0, "key_id": key_id, "chain_id": chain_id,
            "prev_seen_at": prev_seen, "prev_session": prev_session,
            "via_alias": via_alias, "alias_ids": labels,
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
            "SELECT id, role, name, last_seen_at FROM agents WHERE chain_id=? AND session_id=?",
            (chain_id, session_id),
        ).fetchall()
    else:
        bound = conn.execute(
            "SELECT id, role, name, last_seen_at FROM agents WHERE key_id=? AND session_id=?",
            (key_id, session_id),
        ).fetchall()
    live = []
    for r in bound:
        seen = parse_iso(r[3])
        if seen and (now_dt - seen).total_seconds() < 30 * 60:
            live.append(r)
    if len(live) == 1:
        prev_seen = live[0][3] or ""
        _touch_seen(conn, key_id, live[0][0], session_id, now_dt)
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
