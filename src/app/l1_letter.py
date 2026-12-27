"""Letter to future self, stored with each L1, shown twice, included in the next L1 package."""
from __future__ import annotations

import contextvars
import json
import time
from datetime import datetime, timezone

_PENDING = contextvars.ContextVar("skv_l1_letter", default=None)

MAX_POINTS = 5
MAX_POINT_CHARS = 220
CLOSE_STATUSES = ("done", "carried", "dropped")

LETTER_HOW = (
    "First close each point of the previous letter: done / carried / dropped, then write a new letter "
    "(turn(..., l1_summary=..., letter=[\"p1\", ...]): up to 5 short points — unfinished promises, "
    "risks/security, user rules from these 15 steps, focus for the next ~15). "
    "Nothing forgotten vs board/tails: put OPEN_TAILS: <item or T-id> | ... inside l1_summary; omit if nothing."
)


def set_pending(letter):
    return _PENDING.set(letter)


def pending():
    return _PENDING.get()


def parse_letter(raw):
    """Up to 5 short point strings. Accepts list, dict{points, close}, JSON, or newline text."""
    close = []
    points = []
    if raw in (None, "", [], {}):
        return [], []
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("{") or s.startswith("["):
            try:
                raw = json.loads(s)
            except Exception:
                raw = [ln.strip(" -•\t") for ln in s.splitlines() if ln.strip()]
        else:
            raw = [ln.strip(" -•\t") for ln in s.splitlines() if ln.strip()]
    if isinstance(raw, dict):
        close = _parse_close(raw.get("close") or raw.get("letter_close"))
        raw = raw.get("points") or raw.get("letter") or []
    if isinstance(raw, str):
        raw = [raw]
    for item in list(raw or [])[:MAX_POINTS]:
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("point") or "").strip()
            st = str(item.get("status") or "").strip().lower()
            if st in CLOSE_STATUSES:
                close.append(st)
            if text:
                points.append(text[:MAX_POINT_CHARS])
        else:
            text = str(item or "").strip()
            low, _, rest = text.partition(":")
            if low.strip().lower() in CLOSE_STATUSES and not rest.strip():
                close.append(low.strip().lower())
                continue
            if text:
                points.append(text[:MAX_POINT_CHARS])
        if len(points) >= MAX_POINTS:
            break
    return points[:MAX_POINTS], close


def _parse_close(raw):
    out = []
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.replace(",", " ").split() if x.strip()]
    for x in raw or []:
        st = str(x or "").strip().lower()
        if st in CLOSE_STATUSES:
            out.append(st)
    return out


def _conn(uid):
    from app import shelves as _sh
    return _sh.connect(uid)


def ensure(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS l1_letter ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "actor_id TEXT NOT NULL DEFAULT '', "
        "chain_id TEXT NOT NULL DEFAULT '', "
        "l1_sid TEXT NOT NULL DEFAULT '', "
        "points_json TEXT NOT NULL, "
        "created_turn INTEGER NOT NULL DEFAULT 0, "
        "created_at TEXT NOT NULL DEFAULT '', "
        "shown_first INTEGER NOT NULL DEFAULT 0, "
        "shown_fifth INTEGER NOT NULL DEFAULT 0)"
    )


def _norm_actor(actor):
    return str(actor or "").strip()


def _norm_chain(chain):
    ch = str(chain or "").strip()
    return "" if ch == "session" else ch


def _token_hash(token):
    import hashlib
    return hashlib.sha256((token or "").encode()).hexdigest()


def _alias_name(conn, actor):
    """Resolve a raw token or tok: label via agents.token_hash, then actor_alias."""
    from app.room.identity import lookup_actor_alias
    actor = _norm_actor(actor)
    if not actor:
        return ""
    if actor.startswith("tok:"):
        return _norm_actor(lookup_actor_alias(conn, actor))
    th = _token_hash(actor)
    row = conn.execute(
        "SELECT id, name FROM agents WHERE token_hash=? ORDER BY rowid DESC LIMIT 1",
        (th,),
    ).fetchone()
    if row:
        return _norm_actor(row[1] or row[0] or "")
    return _norm_actor(lookup_actor_alias(conn, "tok:" + th[:16]))


def canonical_actor(uid, actor=""):
    """Map an identify token or tok: label to the stable agent name (grok-bot). Leave names as-is."""
    actor = _norm_actor(actor)
    if not actor or not uid:
        return actor
    try:
        from app.room.identity import check_name
        check_name(actor)
        return actor
    except Exception:
        pass
    try:
        c = _conn(uid)
        try:
            named = _alias_name(c, actor)
        finally:
            c.close()
        if named:
            return named
    except Exception:
        pass
    return actor


def actor_aliases(uid, actor=""):
    """Token, tok: label and resolved name so save/attach still meet after a rotate or raw-token write."""
    actor = _norm_actor(actor)
    names = []
    extra = []
    if actor and not actor.startswith("tok:"):
        extra.append("tok:" + _token_hash(actor)[:16])
    for item in (actor, canonical_actor(uid, actor), *extra):
        item = _norm_actor(item)
        if item and item not in names:
            names.append(item)
    if actor.startswith("tok:") and uid:
        named = canonical_actor(uid, actor)
        if named and named not in names:
            names.append(named)
    if actor and uid:
        try:
            c = _conn(uid)
            try:
                rows = c.execute(
                    "SELECT id, name FROM agents WHERE name=? OR id=?",
                    (actor, actor),
                ).fetchall()
            finally:
                c.close()
            for rid, name in rows or []:
                for item in (rid, name):
                    item = _norm_actor(item)
                    if item and item not in names:
                        names.append(item)
        except Exception:
            pass
    return names


def current_turn(uid, chain="", session="mcp"):
    if not uid:
        return 0
    try:
        import os
        from app.turn_pack.core import _DEFAULT_DB, _chain_sess, _load_sess
        db = os.environ.get("SKV_TURN_PACK_DB") or _DEFAULT_DB
        sess = _chain_sess(uid, session or "mcp", chain or "")
        st, _existed = _load_sess(db, uid, sess)
        return int((st or {}).get("turn") or 0)
    except Exception:
        return 0


def save(uid, actor="", chain="", l1_sid="", letter=None, turn_no=0, now=None):
    points, close = parse_letter(letter)
    if not uid:
        return None
    chain = _norm_chain(chain)
    actor = canonical_actor(uid, actor) or _norm_actor(actor)
    if not turn_no:
        turn_no = current_turn(uid, chain=chain)
    try:
        c = _conn(uid)
        try:
            ensure(c)
            prev = _latest_row(c, actor, chain, uid=uid)
            if prev and close:
                pts = list(prev["points"])
                for i, st in enumerate(close):
                    if i >= len(pts):
                        break
                    pts[i]["status"] = st
                    if st == "carried":
                        pts[i]["carry"] = int(pts[i].get("carry") or 0) + 1
                    elif st in ("done", "dropped"):
                        pts[i]["carry"] = int(pts[i].get("carry") or 0)
                c.execute("UPDATE l1_letter SET points_json=? WHERE id=?", (json.dumps(pts, ensure_ascii=False), prev["id"]))
            elif prev and points:
                pts = list(prev["points"])
                for p in pts:
                    if str(p.get("status") or "open") in ("open", "carried", ""):
                        p["status"] = "carried"
                        p["carry"] = int(p.get("carry") or 0) + 1
                c.execute("UPDATE l1_letter SET points_json=? WHERE id=?", (json.dumps(pts, ensure_ascii=False), prev["id"]))
            if not points:
                c.commit()
                return prev
            payload = [{"text": t, "status": "open", "carry": 0} for t in points]
            ts = datetime.fromtimestamp(now or time.time(), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            c.execute(
                "INSERT INTO l1_letter (actor_id, chain_id, l1_sid, points_json, created_turn, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (actor, chain, str(l1_sid or ""), json.dumps(payload, ensure_ascii=False), int(turn_no or 0), ts),
            )
            c.commit()
            return {"id": c.execute("SELECT last_insert_rowid()").fetchone()[0], "points": payload}
        finally:
            c.close()
    except Exception as exc:
        print("[l1_letter] save skipped: %s" % type(exc).__name__, flush=True)
        return None


def _latest_row(c, actor, chain, uid=""):
    names = actor_aliases(uid, actor) if uid else [_norm_actor(actor)]
    names = [n for n in names if n]
    if not names:
        return None
    marks = ",".join("?" * len(names))
    cols = "id, actor_id, chain_id, l1_sid, points_json, created_turn, shown_first, shown_fifth"
    row = None
    if chain:
        row = c.execute(
            "SELECT %s FROM l1_letter WHERE actor_id IN (%s) AND chain_id=? ORDER BY id DESC LIMIT 1"
            % (cols, marks),
            (*names, chain),
        ).fetchone()
    if not row:
        row = c.execute(
            "SELECT %s FROM l1_letter WHERE actor_id IN (%s) ORDER BY id DESC LIMIT 1"
            % (cols, marks),
            tuple(names),
        ).fetchone()
    if not row:
        return None
    try:
        pts = json.loads(row[4] or "[]")
    except Exception:
        pts = []
    if not isinstance(pts, list):
        pts = []
    return {
        "id": int(row[0]),
        "actor_id": row[1] or "",
        "chain_id": row[2] or "",
        "l1_sid": row[3] or "",
        "points": pts,
        "created_turn": int(row[5] or 0),
        "shown_first": int(row[6] or 0),
        "shown_fifth": int(row[7] or 0),
    }


def prev_for_package(uid, actor="", chain=""):
    if not uid:
        return None
    try:
        c = _conn(uid)
        try:
            ensure(c)
            row = _latest_row(c, actor, _norm_chain(chain), uid=uid)
        finally:
            c.close()
    except Exception:
        return None
    if not row or not row["points"]:
        return None
    stuck = [p for p in row["points"] if int(p.get("carry") or 0) >= 3 and str(p.get("status") or "") in ("open", "carried", "")]
    out = {
        "from_l1": row["l1_sid"],
        "points": row["points"],
    }
    if stuck:
        out["suggest_board"] = [
            {"text": p.get("text"), "carry": p.get("carry"),
             "hint": "carried 3 times — add a board item or ask the user"}
            for p in stuck
        ]
    return out


def attach(resp, uid, actor="", chain="", turn_no=0, is_step1=True):
    if not is_step1 or not uid or not isinstance(resp, dict):
        return resp
    # A failed save must not deliver or consume the letter. The next saved turn still shows it.
    if str(resp.get("verdict") or "") == "revise" or resp.get("saved") is False:
        return resp
    try:
        c = _conn(uid)
        try:
            ensure(c)
            row = _latest_row(c, actor, _norm_chain(chain), uid=uid)
            if not row or not row["points"]:
                return resp
            n = int(turn_no or 0)
            show = False
            if row["shown_first"] == 0:
                show = True
                c.execute("UPDATE l1_letter SET shown_first=? WHERE id=?", (n or 1, row["id"]))
            elif row["shown_fifth"] == 0 and row["shown_first"] > 0 and n >= row["shown_first"] + 5:
                show = True
                c.execute("UPDATE l1_letter SET shown_fifth=? WHERE id=?", (n, row["id"]))
            if show:
                c.commit()
                resp["letter_from_past"] = {
                    "from_l1": row["l1_sid"],
                    "points": row["points"],
                    "created_turn": row["created_turn"],
                }
        finally:
            c.close()
    except Exception as exc:
        print("[l1_letter] attach skipped: %s" % type(exc).__name__, flush=True)
    return resp
