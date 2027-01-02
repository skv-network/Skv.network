"""Letter to future self. Saved with an L1, an L2, or on its own.

Shown on the 1st, 5th and 10th counted step after it is written, and once more
after a new session or a compression. The field is letter_from_past, pinned first
so a truncated step-1 still shows it. A save (a payload with verdict) does not
consume a ping. The shown_* mark sticks only when letter_from_past is still on
the response that leaves.
"""
from __future__ import annotations

import contextvars
import json
import re
import time
from datetime import datetime, timezone

_PENDING = contextvars.ContextVar("skv_l1_letter", default=None)
_PING = contextvars.ContextVar("skv_l1_letter_ping", default=None)
_SHOWN_COLS = ("shown_first", "shown_fifth", "shown_reset", "shown_tenth")

MAX_POINTS = 5
CLOSE_STATUSES = ("done", "carried", "dropped")

LETTER_HOW = (
    "First close each point of the previous letter: done / carried / dropped, then write a new letter "
    "(turn(..., l1_summary=..., letter=[\"p1\", ...]): up to 5 short points — "
    "logic errors, unfinished work, forgotten items, next steps). "
    "This L1 and letter replace the per-answer VERIFY/CORRECT pass. "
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
                points.append(text)
        else:
            text = str(item or "").strip()
            low, _, rest = text.partition(":")
            if low.strip().lower() in CLOSE_STATUSES and not rest.strip():
                close.append(low.strip().lower())
                continue
            if text:
                points.append(text)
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
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(l1_letter)").fetchall()}
    if "shown_reset" not in cols:
        conn.execute("ALTER TABLE l1_letter ADD COLUMN shown_reset INTEGER NOT NULL DEFAULT 0")
    if "shown_tenth" not in cols:
        conn.execute("ALTER TABLE l1_letter ADD COLUMN shown_tenth INTEGER NOT NULL DEFAULT 0")


def _norm_actor(actor):
    return str(actor or "").strip()


def _norm_chain(chain):
    ch = str(chain or "").strip()
    return "" if ch == "session" else ch


def _token_hash(token):
    import hashlib
    return hashlib.sha256((token or "").encode()).hexdigest()


def storage_actor(actor):
    """What may be written to l1_letter.actor_id: an agent name or a tok:<hash16> label.
    A raw token is never stored; anything else that is not a name is stored as its hash label."""
    actor = _norm_actor(actor)
    if not actor:
        return ""
    if actor.startswith("tok:") or actor.startswith("unidentified@"):
        return actor
    try:
        from app.room.identity import check_name
        return check_name(actor)
    except Exception:
        pass
    # A short lowercase label is not a credential. A raw token is hashed.
    if re.fullmatch(r"[a-z0-9-]{1,80}", actor):
        return actor
    return "tok:" + _token_hash(actor)[:16]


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
    actor = storage_actor(actor)
    if not turn_no:
        turn_no = current_turn(uid, chain=chain)
    try:
        c = _conn(uid)
        try:
            ensure(c)
            prev = _latest_row(c, actor, chain)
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


def _latest_row(c, actor, chain):
    """Newest letter of this actor in this chain. No other chain is consulted."""
    actor = storage_actor(actor)
    if not actor:
        return None
    cols = "id, actor_id, chain_id, l1_sid, points_json, created_turn, shown_first, shown_fifth, shown_reset, shown_tenth"
    row = c.execute(
        "SELECT %s FROM l1_letter WHERE actor_id=? AND chain_id=? ORDER BY id DESC LIMIT 1" % cols,
        (actor, _norm_chain(chain)),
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
        "shown_reset": int(row[8] or 0),
        "shown_tenth": int(row[9] or 0),
    }


def _pin_front(resp, key):
    """Keep this key first so a truncated tool result still contains it."""
    if not isinstance(resp, dict) or key not in resp:
        return resp
    val = resp.pop(key)
    ordered = {key: val}
    ordered.update(resp)
    resp.clear()
    resp.update(ordered)
    return resp


def prev_for_package(uid, actor="", chain=""):
    if not uid:
        return None
    try:
        c = _conn(uid)
        try:
            ensure(c)
            row = _latest_row(c, actor, chain)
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


def drop_pending_ping():
    """Forget a mark that this call will not undo. Tests use this in tearDown."""
    _PING.set(None)


def _is_save_payload(resp):
    """A save carries verdict. Context (mode starts with context) is not a save."""
    if not isinstance(resp, dict) or "verdict" not in resp:
        return False
    mode = str(resp.get("mode") or "")
    return not mode.startswith("context")


def _arm_ping(uid, row_id, col, prev, new):
    if col not in _SHOWN_COLS:
        return
    _PING.set({
        "uid": uid,
        "id": int(row_id),
        "col": col,
        "prev": int(prev),
        "new": int(new),
    })


def release_if_undelivered(resp):
    """Keep shown_* only when letter_from_past is still on the outgoing object.

    Returns True when resp itself changed (key order). A missing letter rolls
    the column back to the value from before this attach. Never adds a ping key.
    """
    ping = _PING.get()
    _PING.set(None)
    if isinstance(resp, dict):
        resp.pop("_letter_ping", None)
    if not ping:
        return False
    if isinstance(resp, dict) and "letter_from_past" in resp:
        first = next(iter(resp), None) == "letter_from_past"
        _pin_front(resp, "letter_from_past")
        return not first
    col = ping.get("col")
    if col not in _SHOWN_COLS or not ping.get("uid"):
        return False
    try:
        c = _conn(ping["uid"])
        try:
            ensure(c)
            row = c.execute(
                "SELECT %s FROM l1_letter WHERE id=?" % col, (int(ping["id"]),)
            ).fetchone()
            if row and int(row[0] or 0) == int(ping["new"]):
                c.execute(
                    "UPDATE l1_letter SET %s=? WHERE id=?" % col,
                    (int(ping["prev"]), int(ping["id"])),
                )
                c.commit()
        finally:
            c.close()
    except Exception as exc:
        print("[l1_letter] release skipped: %s" % type(exc).__name__, flush=True)
    return False


def rearm_reset(uid, actor="", chain=""):
    """Compaction shows the latest letter again, even when shown_reset was already used."""
    if not uid:
        return False
    try:
        c = _conn(uid)
        try:
            ensure(c)
            row = _latest_row(c, actor, chain)
            if not row:
                return False
            if int(row.get("shown_reset") or 0) == 0:
                return True
            c.execute("UPDATE l1_letter SET shown_reset=0 WHERE id=?", (int(row["id"]),))
            c.commit()
            return True
        finally:
            c.close()
    except Exception:
        return False


def attach(resp, uid, actor="", chain="", turn_no=0, is_step1=True, on_reset=False):
    _PING.set(None)
    if not is_step1 or not uid or not isinstance(resp, dict):
        return resp
    # A failed save must not deliver or consume the letter. The next step still shows it.
    if str(resp.get("verdict") or "") == "revise" or resp.get("saved") is False:
        return resp
    # A save response is not a delivery. Do not advance shown_* on it.
    if _is_save_payload(resp):
        return resp
    try:
        c = _conn(uid)
        try:
            ensure(c)
            row = _latest_row(c, actor, chain)
            if not row or not row["points"]:
                return resp
            n = int(turn_no or 0)
            created = int(row.get("created_turn") or 0)
            shown_first = int(row.get("shown_first") or 0)
            shown_fifth = int(row.get("shown_fifth") or 0)
            shown_tenth = int(row.get("shown_tenth") or 0)
            shown_reset = int(row.get("shown_reset") or 0)
            col = None
            prev = 0
            new = n or 1
            if created > 0:
                delta = n - created
                if delta == 1 and shown_first == 0:
                    col = "shown_first"
                    prev = 0
                    new = n
                elif delta == 5 and shown_fifth == 0:
                    col = "shown_fifth"
                    prev = 0
                    new = n
                elif delta == 10 and shown_tenth == 0:
                    col = "shown_tenth"
                    prev = 0
                    new = n
                elif on_reset and shown_reset == 0:
                    # Recovery pack after compression or new session brings the letter back once.
                    col = "shown_reset"
                    prev = 0
                    new = n or 1
            else:
                # Legacy rows written with created_turn=0: anchor turn 1 at first step-1 seen.
                if shown_first == 0 and n >= 1:
                    col = "shown_first"
                    prev = 0
                    new = n
                elif shown_first > 0 and (n - shown_first) == 4 and shown_fifth == 0:
                    col = "shown_fifth"
                    prev = 0
                    new = n
                elif shown_first > 0 and (n - shown_first) == 9 and shown_tenth == 0:
                    col = "shown_tenth"
                    prev = 0
                    new = n
                elif on_reset and shown_reset == 0:
                    col = "shown_reset"
                    prev = 0
                    new = n or 1
            if col:
                resp["letter_from_past"] = {
                    "from_l1": row["l1_sid"],
                    "points": row["points"],
                    "created_turn": row["created_turn"],
                }
                _pin_front(resp, "letter_from_past")
                c.execute(
                    "UPDATE l1_letter SET %s=? WHERE id=?" % col,
                    (new, row["id"]),
                )
                c.commit()
                _arm_ping(uid, row["id"], col, prev, new)
        finally:
            c.close()
    except Exception as exc:
        print("[l1_letter] attach skipped: %s" % type(exc).__name__, flush=True)
    return resp
