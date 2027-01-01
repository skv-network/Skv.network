"""Line filter inside candidate retrieval (B10).

HNSW and events_fts_stem are per-account and not line-shadowed. Filtering after top-k
lets other lines crowd out the caller's hits. Apply the line scope while retrieving:
vector over-fetch + keep until enough visible; FTS with a temp-table condition.
lines=all -> LINE_CTX is None -> no filter.
"""
from app.search_text import _line_ctx, _visible


def ctx():
    return _line_ctx()


def visible(eid):
    return _visible(ctx(), eid)


def _worker_allowed(conn=None, uid=""):
    """Return allowed event_id set for active worker turn, or None when not in worker mode."""
    try:
        from app import worker_turn as _wt
        if not _wt.is_worker_active():
            return None
        w = _wt.current_worker() or {}
        eff_uid = str(uid or w.get("uid") or "")
        proj = str(w.get("project") or "")
        ch = str(w.get("chain_id") or "")
        cache_key = (eff_uid, proj, ch)
        if conn is None and w.get("_vis_key") == cache_key and isinstance(w.get("_vis_ids"), set):
            return w["_vis_ids"]
        own_conn = False
        if conn is None and eff_uid:
            conn = _wt._open_user_db(eff_uid)
            own_conn = conn is not None
        if conn is None:
            return None
        try:
            ids = _wt.worker_visible_ids(conn, uid=eff_uid, active_project=proj, chain_id=ch)
        finally:
            if own_conn:
                try:
                    conn.close()
                except Exception:
                    pass
        w["_vis_key"] = cache_key
        w["_vis_ids"] = ids
        return ids
    except Exception:
        return None


def _worker_hit_ok(allowed, eid):
    if allowed is None:
        return True
    s = str(eid or "")
    if s in allowed:
        return True
    if "::" in s and s.split("::", 1)[1] in allowed:
        return True
    return False


def _worker_vis_clause(conn):
    w_ids = _worker_allowed(conn=conn)
    if w_ids is None:
        return ""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _skv_worker(id TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM _skv_worker")
    if not w_ids:
        return "AND 0"
    conn.executemany("INSERT OR IGNORE INTO _skv_worker VALUES (?)", [(i,) for i in w_ids])
    return "AND event_id IN (SELECT id FROM _skv_worker)"


def take(pairs, k=None):
    """[(eid, score), ...] -> only visible, optionally cut to k."""
    c = ctx()
    w_ids = _worker_allowed()
    if not c and w_ids is None:
        return list(pairs[:k] if k is not None else pairs)
    out = [(e, s) for e, s in pairs if (not c or _visible(c, e)) and _worker_hit_ok(w_ids, e)]
    return out[:k] if k is not None else out


def attach_vis(conn):
    """Temp table of the caller's visible event ids on this connection. Returns SQL AND-clause or ''."""
    w_clause = _worker_vis_clause(conn)
    c = ctx()
    if not c:
        return w_clause
    ids = list(c.get("ids") or [])
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _skv_line(id TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM _skv_line")
    if ids:
        conn.executemany("INSERT OR IGNORE INTO _skv_line VALUES (?)", [(i,) for i in ids])
    if c.get("mode") == "deny":
        if not ids:
            return w_clause
        return ("AND event_id NOT IN (SELECT id FROM _skv_line) " + w_clause).strip()
    # allow: only the tagged own-line ids (untagged belong to main, so a non-main line sees tagged-own only)
    if not ids:
        return "AND 0"
    return ("AND event_id IN (SELECT id FROM _skv_line) " + w_clause).strip()


def semantic_visible(uid, query, k=80, cap=4000):
    """Vector hits with line filter applied before the cut. Over-fetches until k visible or the index is exhausted."""
    from app import semantic as _sem
    c = ctx()
    filtering = bool(c) or (_worker_allowed(uid=uid) is not None)
    fetch = k if not filtering else min(cap, max(int(k) * 8, 200))
    last = -1
    vec = None
    while True:
        hits, vec = _sem.semantic_events(uid, query, k=fetch)
        vis = take([(e, s) for e, s in hits if str(e).startswith(str(uid) + "::")], k)
        got = len(hits)
        if len(vis) >= k or not filtering or got <= last or got < fetch:
            return vis, vec
        last = got
        nxt = min(cap, fetch * 2)
        if nxt <= fetch:
            return vis, vec
        fetch = nxt
