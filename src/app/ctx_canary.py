"""Hidden compaction canary (GB-92).

The server hands the agent a 4-char ctx_tag inside the raw turn response (step 2 and step_one).
The agent echoes it on the next step 1. After a context compaction the raw tool results are gone,
so the tag is missing or stale and the server runs the step_one recovery itself.
Turn off with SKV_CTX_CANARY=0 (also false/off/no).
"""
from __future__ import annotations

import os
import secrets
import time


def enabled() -> bool:
    return os.environ.get("SKV_CTX_CANARY", "1").strip().lower() not in ("0", "false", "off", "no")


def _key(actor, session) -> str:
    return (str(actor or "").strip() + "|" + str(session or "").strip())[:200]


def _conn(uid):
    from app import shelves as _sh
    c = _sh.connect(uid)
    c.execute(
        "CREATE TABLE IF NOT EXISTS ctx_canary ("
        "actor TEXT PRIMARY KEY, tag TEXT NOT NULL, updated_at REAL NOT NULL)"
    )
    return c


def _label(actor) -> str:
    try:
        from app.l1_letter import storage_actor
        return storage_actor(actor) or str(actor or "").strip()
    except Exception:
        return str(actor or "").strip()


def check(uid, actor, session, incoming_tag) -> bool:
    """True when a stored tag exists for this actor/session and the echoed tag is missing or different."""
    if not enabled() or not uid:
        return False
    try:
        c = _conn(uid)
        try:
            row = c.execute("SELECT tag FROM ctx_canary WHERE actor=?", (_key(_label(actor), session),)).fetchone()
        finally:
            c.close()
    except Exception:
        return False
    if not row or not row[0]:
        return False
    return str(incoming_tag or "").strip() != str(row[0])


def issue(uid, actor, session):
    """Store and return a fresh 4-char tag, or None when the canary is off."""
    if not enabled() or not uid:
        return None
    tag = secrets.token_hex(2)
    try:
        c = _conn(uid)
        try:
            c.execute(
                "INSERT OR REPLACE INTO ctx_canary (actor, tag, updated_at) VALUES (?,?,?)",
                (_key(_label(actor), session), tag, time.time()),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return None
    return tag


def _as_dict(resp):
    import json
    if isinstance(resp, dict):
        return resp, False
    if isinstance(resp, str):
        try:
            obj = json.loads(resp)
        except Exception:
            return None, False
        return (obj, True) if isinstance(obj, dict) else (None, False)
    return None, False


def finish(resp, uid, actor, session, *, step1: bool, detected: bool):
    """Attach ctx_tag to step 2 (saved) and step_one responses; mark a detected compaction."""
    if not enabled():
        return resp
    obj, was_str = _as_dict(resp)
    if obj is None or obj.get("error"):
        return resp
    is_step_one = bool(obj.get("step_one")) or str(obj.get("layer_mode") or "").lower() == "step_one" \
        or isinstance(obj.get("step_one_context"), dict)
    saved = obj.get("saved")
    is_saved = saved is True or (isinstance(saved, dict) and bool(saved))
    if detected:
        obj["compaction_detected"] = True
    if (not step1 and is_saved) or is_step_one or detected:
        tag = issue(uid, actor, session)
        if tag:
            obj["ctx_tag"] = tag
    if was_str:
        import json
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return obj
