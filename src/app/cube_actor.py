"""Stamp the stable actor on a new cube and tell the other agent on the account.

The account email stays in created_by. actor is the identify name (grok-build,
grok-bot), never a per-window session name. A missing or bad token leaves actor
empty. This module does not guess the most recently seen agent.
"""
import re

_WINDOW = re.compile(r"^[bt]\d{1,4}-", re.I)


def api_key_from_request(request):
    """The caller's API key. /api/v7 skips the auth middleware, so request.state.api_key is never set
    there: read the same headers the key check reads (Bearer, then X-API-Key)."""
    if request is None:
        return ""
    key = getattr(getattr(request, "state", None), "api_key", "") or ""
    if key:
        return str(key).strip()
    try:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return (request.headers.get("x-api-key") or "").strip()
    except Exception:
        return ""


def resolve_actor(api_key, agent_token="", session_id="", user_id=""):
    """Actor id from a real agent_token. Empty when the token is missing or bad."""
    agent_token = (agent_token or "").strip()
    session_id = (session_id or "").strip()
    api_key = (api_key or "").strip()
    user_id = (user_id or "").strip()
    if not agent_token or (not api_key and not user_id):
        return ""
    try:
        from app.room.bridge import gate, lookup_key, open_account
        info = lookup_key(api_key) if api_key else None
        if info:
            conn = open_account(info)
            try:
                who = gate(info, conn, agent_token=agent_token, session_id=session_id or "mcp")
            finally:
                conn.close()
            if isinstance(who, dict) and who.get("ok") and not who.get("implicit") and not who.get("error"):
                actor = str(who.get("actor_id") or "")[:80]
                if actor and not _WINDOW.match(actor):
                    return actor
        eff_uid = user_id or (info.get("user_id") if isinstance(info, dict) else "") or ""
        if eff_uid:
            import os, sqlite3
            from app.memory_v2 import db_path
            from app.room.identity import token_hash
            path = db_path(eff_uid)
            if not path or not os.path.isfile(path):
                return ""
            conn = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True, timeout=5)
            try:
                th = token_hash(agent_token)
                row = conn.execute(
                    "SELECT name, id FROM agents WHERE token_hash=? LIMIT 1",
                    (th,),
                ).fetchone()
            finally:
                conn.close()
            if not row or not (row[0] or row[1]):
                return ""
            actor = str(row[0] or row[1])[:80]
            if _WINDOW.match(actor):
                return ""
            return actor
        return ""
    except Exception:
        return ""


def announce(api_key, cube_id, actor, session_id="", topic=""):
    """After the cube commit: one room event the other agent can see in while_away."""
    if not (api_key or "").strip() or not cube_id or not (actor or "").strip():
        return None
    try:
        from app.room.bridge import lookup_key, open_account
        from app.room.events import record_event
        info = lookup_key(api_key)
        if not info:
            return None
        conn = open_account(info)
        try:
            label = (topic or cube_id)[:40]
            gist = ("%s wrote %s" % (actor, label))[:100]
            return record_event(
                conn, info.get("chain_id") or "", info.get("key_id") or "", actor,
                session_id or "", kind="cube_write", text=gist,
                event_id="cube-%s" % cube_id, gist=gist,
            )
        finally:
            conn.close()
    except Exception as exc:
        print("[cube_actor] announce skipped: %s" % type(exc).__name__, flush=True)
        return None
