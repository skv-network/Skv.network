"""Ids already shown in turn auto-context, last 10 steps per agent and chain.

Forced search (memory_search) and deferred search (memory_recall_later) do not
call this. A step that is not begun is left untouched, so tests and other
callers keep their lists.
"""
import json
import os
import sqlite3
import time
import uuid
import contextvars

_STEP = contextvars.ContextVar("skv_shown_step", default="")
_DROPPED = contextvars.ContextVar("skv_shown_dropped", default=None)

STEPS = 10
_KEEP_STEPS = STEPS + 1  # the open step plus the ten before it
_LINE = "already shown recently: "


def _db_path():
    return os.environ.get("SKV_SHOWN_RECENT_DB") or "/data/skv/metadata_store/shown_recent.db"


def begin_step():
    """One auto-context step. Later filters in this call share it."""
    _STEP.set(uuid.uuid4().hex)
    _DROPPED.set([])


def end_step():
    _STEP.set("")
    _DROPPED.set([])


def current_line():
    dropped = _DROPPED.get() or []
    if not dropped:
        return ""
    return _LINE + ", ".join(dropped)


def stamp(obj):
    """Put the short line on the turn object when this step dropped ids."""
    if not isinstance(obj, dict):
        return obj
    line = current_line()
    if line:
        obj["shown_recent"] = line
    return obj


def hit_ids(hit):
    """Event id and summary id for one displayed auto hit."""
    if not isinstance(hit, dict):
        return []
    out = []
    cid = str(hit.get("context_id") or "").strip()
    eid = str(hit.get("event_id") or hit.get("full_eid") or "").strip()
    sev = str(hit.get("sev") or hit.get("ev") or "").strip()
    if cid:
        out.append(cid)
    if eid:
        out.append(eid)
        short = eid.split("::")[-1]
        if short and short not in out:
            out.append(short)
    if sev and sev not in out:
        out.append(sev)
    return out


def _label(ids, matched):
    for item in ids:
        if item in matched and (item.startswith("l1:") or item.startswith("l2:")):
            return item
    for item in ids:
        if item in matched and "::" not in item:
            return item
    for item in ids:
        if item in matched:
            return item.split("::")[-1]
    return ""


def _note(labels):
    cur = list(_DROPPED.get() or [])
    for label in labels:
        if label and label not in cur:
            cur.append(label)
    _DROPPED.set(cur)


def _connect():
    path = _db_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS shown_steps ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL, chain TEXT NOT NULL, "
        "step TEXT NOT NULL, ids TEXT NOT NULL, t REAL NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS shown_steps_ac ON shown_steps(agent, chain, id)"
    )
    return conn


def _previous(conn, agent, chain, step):
    rows = conn.execute(
        "SELECT step, ids FROM shown_steps WHERE agent=? AND chain=? ORDER BY id DESC",
        (agent, chain),
    ).fetchall()
    seen = []
    found = set()
    for prev_step, blob in rows:
        if prev_step == step:
            continue
        if prev_step not in seen:
            if len(seen) >= STEPS:
                break
            seen.append(prev_step)
        try:
            loaded = json.loads(blob or "[]")
        except Exception:
            loaded = []
        for item in loaded:
            if item:
                found.add(str(item))
    return found


def _remember(conn, agent, chain, step, ids):
    fresh = []
    for item in ids:
        text = str(item or "").strip()
        if text and text not in fresh:
            fresh.append(text)
    row = conn.execute(
        "SELECT id, ids FROM shown_steps WHERE agent=? AND chain=? AND step=?",
        (agent, chain, step),
    ).fetchone()
    if row:
        try:
            have = json.loads(row[1] or "[]")
        except Exception:
            have = []
        merged = list(have)
        for item in fresh:
            if item not in merged:
                merged.append(item)
        conn.execute(
            "UPDATE shown_steps SET ids=?, t=? WHERE id=?",
            (json.dumps(merged, ensure_ascii=False), time.time(), row[0]),
        )
    else:
        conn.execute(
            "INSERT INTO shown_steps(agent, chain, step, ids, t) VALUES (?,?,?,?,?)",
            (agent, chain, step, json.dumps(fresh, ensure_ascii=False), time.time()),
        )
    rows = conn.execute(
        "SELECT id, step FROM shown_steps WHERE agent=? AND chain=? ORDER BY id DESC",
        (agent, chain),
    ).fetchall()
    keep_steps = []
    keep_ids = []
    for row_id, prev_step in rows:
        if prev_step not in keep_steps:
            if len(keep_steps) >= _KEEP_STEPS:
                continue
            keep_steps.append(prev_step)
        if prev_step in keep_steps:
            keep_ids.append(row_id)
    for row_id, _prev in rows:
        if row_id not in keep_ids:
            conn.execute("DELETE FROM shown_steps WHERE id=?", (row_id,))
    conn.commit()


def clear(agent, chain=""):
    """Drop the shown-id window for one agent and chain. Compaction calls this."""
    agent = str(agent or "").strip()
    chain = str(chain or "").strip()
    if not agent:
        return 0
    try:
        conn = _connect()
    except Exception:
        return 0
    try:
        cur = conn.execute(
            "DELETE FROM shown_steps WHERE agent=? AND chain=?",
            (agent, chain),
        )
        conn.commit()
        return int(cur.rowcount or 0)
    except Exception:
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def filter_shown(hits, ident=None, agent=None, chain=None):
    """Drop hits whose event id or summary id was shown in the previous 10 steps.

    The list is not refilled. No active step, or no agent, leaves the list as it is.
    """
    rows = [h for h in (hits or [])]
    step = _STEP.get() or ""
    if not step:
        return rows
    if agent is None:
        try:
            from app.turn_context import current_agent
            agent = current_agent()
        except Exception:
            agent = ""
    if chain is None:
        try:
            from app.turn_context import current_chain
            chain = current_chain()
        except Exception:
            chain = ""
    agent = str(agent or "").strip()
    chain = str(chain or "").strip()
    if not agent:
        return rows
    ident = ident or hit_ids
    try:
        conn = _connect()
    except Exception:
        return rows
    try:
        prev = _previous(conn, agent, chain, step)
        kept = []
        shown = []
        dropped = []
        for hit in rows:
            try:
                ids = [str(x).strip() for x in (ident(hit) or []) if str(x).strip()]
            except Exception:
                ids = []
            matched = set(ids) & prev
            if matched:
                label = _label(ids, matched)
                if label:
                    dropped.append(label)
                continue
            kept.append(hit)
            shown.extend(ids)
        _remember(conn, agent, chain, step, shown)
        _note(dropped)
        return kept
    except Exception:
        return rows
    finally:
        try:
            conn.close()
        except Exception:
            pass
