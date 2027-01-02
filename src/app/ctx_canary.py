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
    cols = {str(r[1]) for r in c.execute("PRAGMA table_info(ctx_canary)").fetchall()}
    if "miss" not in cols:
        c.execute("ALTER TABLE ctx_canary ADD COLUMN miss INTEGER NOT NULL DEFAULT 0")
        c.commit()
    return c


def _label(actor) -> str:
    try:
        from app.l1_letter import storage_actor
        return storage_actor(actor) or str(actor or "").strip()
    except Exception:
        return str(actor or "").strip()


def check(uid, actor, session, incoming_tag) -> bool:
    """True when a stored tag exists for this actor/session and the echoed tag is missing or different.

    Read-only. The miss counter moves in observe().
    """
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


def observe(uid, actor, session, incoming_tag) -> str:
    """Classify this step-1 tag and persist the miss streak.

    new   — no stored tag yet (first turn of the session). No recovery.
    match — echoed tag matches. Miss counter resets to 0.
    light — first missing or stale tag in a row.
    full  — second or later miss in a row.
    off   — canary disabled, no user, or the shelf could not be read.
    """
    if not enabled() or not uid:
        return "off"
    key = _key(_label(actor), session)
    try:
        c = _conn(uid)
        try:
            row = c.execute(
                "SELECT tag, COALESCE(miss, 0) FROM ctx_canary WHERE actor=?",
                (key,),
            ).fetchone()
            if not row or not row[0]:
                return "new"
            stored = str(row[0])
            miss = int(row[1] or 0)
            if str(incoming_tag or "").strip() == stored:
                if miss:
                    c.execute(
                        "UPDATE ctx_canary SET miss=0, updated_at=? WHERE actor=?",
                        (time.time(), key),
                    )
                    c.commit()
                return "match"
            miss = 1 if miss <= 0 else miss + 1
            c.execute(
                "UPDATE ctx_canary SET miss=?, updated_at=? WHERE actor=?",
                (miss, time.time(), key),
            )
            c.commit()
            return "light" if miss == 1 else "full"
        finally:
            c.close()
    except Exception:
        return "off"


def miss_count(uid, actor, session) -> int:
    """Current miss streak. Zero when the canary is off or the row is missing."""
    if not enabled() or not uid:
        return 0
    key = _key(_label(actor), session)
    try:
        c = _conn(uid)
        try:
            row = c.execute(
                "SELECT COALESCE(miss, 0) FROM ctx_canary WHERE actor=?",
                (key,),
            ).fetchone()
        finally:
            c.close()
    except Exception:
        return 0
    return int(row[0] or 0) if row else 0


def pack_for_miss(level, miss) -> str:
    """light on the first miss. full on the second and every fifth miss after that.

    Later misses stay a short pack so a save that never echoes the tag does not
    rebuild step_one on every turn.
    """
    if level == "light":
        return "light"
    if level == "full":
        n = int(miss or 0)
        if n <= 2 or (n - 2) % 5 == 0:
            return "full"
        return "light"
    return ""


def observe_pack(uid, actor, session, incoming_tag) -> str:
    """Observe a tag echo and map the miss streak to '' | 'light' | 'full'."""
    level = observe(uid, actor, session, incoming_tag)
    if level in ("light", "full"):
        return pack_for_miss(level, miss_count(uid, actor, session))
    return ""


def _stronger(a, b) -> str:
    rank = {"": 0, "light": 1, "full": 2}
    return a if rank.get(a, 0) >= rank.get(b, 0) else b


def _queue_non_recovery_heavy(obj, uid, session, chain):
    """When recovery owns the turn, queue any displaced heavy payloads instead of dropping them."""
    try:
        from app.turn_layer import keep_one_heavy as _one_heavy
        queued = _one_heavy(obj)
    except Exception:
        queued = []
    if not queued:
        return []
    if "profile" in queued and uid:
        try:
            from app import profile as _pf_hold
            _pf_hold.mark_hold_full(uid, session or "", chain or "")
        except Exception:
            pass
    try:
        pack_db = (os.environ.get("SKV_TURN_PACK_DB") or "").strip()
        if not pack_db:
            from app.turn_pack.core import pack_db_for_server as _tp_db
            pack_db = _tp_db()
        if pack_db and uid:
            from app.turn_pack.core import note_heavy_queue as _note_q
            _note_q(pack_db, uid, session or "", queued, l2_held=("l2" in queued))
    except Exception:
        pass
    return queued


def note_straight_save(resp, uid, actor, session, incoming_tag, *, compressed=False, context_reset=False, compressed_at="", chain=""):
    """A draft save with no step 1 is an echo point. Compaction can skip step 1.

    Returns (resp, detected, light). Pops the internal skip keys.
    """
    obj, was_str = _as_dict(resp)
    if not isinstance(obj, dict):
        return resp, False, False
    no_step1 = bool(obj.pop("_no_step1", False))
    streak = str(obj.pop("step1_recovery", "") or "")
    detected = False
    light = False
    blocked = bool(compressed or context_reset or str(compressed_at or "").strip())
    if no_step1 and not blocked:
        level = observe(uid, actor, session, incoming_tag) if uid else "off"
        kind = pack_for_miss(level, miss_count(uid, actor, session)) if level in ("light", "full") else ""
        # When the tag canary is already escalating on its own 5-turn full cadence,
        # do not layer the out-of-phase skip-streak full on top (avoids back-to-back fulls).
        if not kind and streak in ("light", "full"):
            kind = streak
        if kind == "full":
            try:
                from app.step_one_pack import attach_step_one
                attach_step_one(obj, {"user": uid or "", "chain": chain or "", "chain_id": chain or ""}, copy_top=False)
                obj["step_one"] = True
                obj["compaction_restart"] = True
                obj["layer_mode"] = "step_one"
                _queue_non_recovery_heavy(obj, uid, session, chain)
                obj.pop("duty_now", None)
                for key in _HEAVY:
                    if key != "step_one_context":
                        obj.pop(key, None)
                detected = True
            except Exception:
                light = True
                detected = True
        elif kind == "light":
            light = True
            detected = True
    if was_str:
        import json
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")), detected, light
    return obj, detected, light


def restart_ball(uid, actor, session):
    """Compaction starts the tag ball over. The miss counter returns to 0.

    This is the tag-echo streak, not the step-1 skip counter. A later issue()
    stores the fresh tag. Only a matching echo used to clear the miss.
    """
    if not enabled() or not uid:
        return False
    key = _key(_label(actor), session)
    try:
        c = _conn(uid)
        try:
            c.execute("UPDATE ctx_canary SET miss=0 WHERE actor=?", (key,))
            c.commit()
            return True
        finally:
            c.close()
    except Exception:
        return False


def issue(uid, actor, session):
    """Store and return a fresh 4-char tag, or None when the canary is off.

    A new tag does not clear the miss counter. Only a matching echo does.
    """
    if not enabled() or not uid:
        return None
    tag = secrets.token_hex(2)
    key = _key(_label(actor), session)
    try:
        c = _conn(uid)
        try:
            row = c.execute("SELECT COALESCE(miss, 0) FROM ctx_canary WHERE actor=?", (key,)).fetchone()
            miss = int(row[0] or 0) if row else 0
            c.execute(
                "INSERT OR REPLACE INTO ctx_canary (actor, tag, updated_at, miss) VALUES (?,?,?,?)",
                (key, tag, time.time(), miss),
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


_HEAVY = (
    "step_one_context", "l1_material", "l2_material", "profile_full", "project_view",
    "profile", "profile_digest", "profile_strict", "project_profile",
    "facts", "facts_seen", "facts_note", "memory", "cubes", "constitution_full",
    "project_map", "project_map_skeleton", "project_map_text", "board", "duties",
    "summary_due", "open_tails", "ctx", "recalled", "while_away", "inbox",
    "search_options", "self_check", "deep_search", "deep_search_call",
    "constitution_manifest", "constitution",
)


def _clip(text, limit):
    s = " ".join(str(text or "").split())
    if len(s) <= limit:
        return s
    return s[:limit].rstrip() + "…"


def _compact_duty(duty):
    if not isinstance(duty, dict):
        return None
    out = {}
    for key in ("id", "kind", "reminded"):
        if duty.get(key) not in (None, ""):
            out[key] = duty.get(key)
    do = _clip(duty.get("do") or "", 1500)
    if do:
        out["do"] = do
    for key in ("text", "instruction"):
        bit = _clip(duty.get(key) or "", 800)
        if bit:
            out[key] = bit
    return out or None


def _last_letter(uid, actor, chain):
    try:
        from app.l1_letter import prev_for_package
        row = prev_for_package(uid, actor, chain)
    except Exception:
        row = None
    if not isinstance(row, dict):
        return None
    points = []
    for p in list(row.get("points") or [])[:6]:
        if isinstance(p, dict):
            points.append({"text": _clip(p.get("text") or "", 400), "status": str(p.get("status") or "")})
        else:
            points.append({"text": _clip(p, 400)})
    if not points:
        return None
    return {"from_l1": str(row.get("from_l1") or ""), "points": points}


def _last_l1(uid, chain):
    from app.step_one_pack import _open_events_conn
    conn = _open_events_conn(uid)
    if conn is None:
        return None
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(summary_l1)").fetchall()}
        if "summary_text" not in cols:
            return None
        ch_col = "chain_id" if "chain_id" in cols else ""
        sql = (
            "SELECT rowid, summary_text, from_rowid, to_rowid FROM summary_l1 "
            "WHERE summary_text IS NOT NULL AND TRIM(summary_text) != '' "
        )
        params = ()
        ch = str(chain or "").strip()
        if ch and ch != "session" and ch_col:
            sql += "AND chain_id=? "
            params = (ch,)
        sql += "ORDER BY COALESCE(to_rowid, 0) DESC, rowid DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        if not row and params:
            row = conn.execute(
                "SELECT rowid, summary_text, from_rowid, to_rowid FROM summary_l1 "
                "WHERE summary_text IS NOT NULL AND TRIM(summary_text) != '' "
                "ORDER BY COALESCE(to_rowid, 0) DESC, rowid DESC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        return {
            "id": "l1:%d" % int(row[0]),
            "text": _clip(row[1] or "", 1200),
            "from_rowid": row[2],
            "to_rowid": row[3],
        }
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _last_turns(uid, chain, limit=5):
    from app.step_one_pack import _chain_filter_sql, _open_events_conn, _short_eid, _table_cols, parse_qa
    conn = _open_events_conn(uid)
    if conn is None:
        return []
    try:
        ev_cols = _table_cols(conn, "event_metadata")
        if not ev_cols:
            return []
        raw_col = "raw_dialogue" if "raw_dialogue" in ev_cols else "''"
        ess_col = "essence" if "essence" in ev_cols else "''"
        kind_col = "kind" if "kind" in ev_cols else "''"
        ch_sql, ch_params = _chain_filter_sql(ev_cols, chain, user=uid)
        sql = (
            f"SELECT rowid, event_id, {raw_col}, {kind_col}, {ess_col} "
            f"FROM event_metadata WHERE ({raw_col} IS NOT NULL AND {raw_col} != '')"
            f"{ch_sql} ORDER BY rowid DESC LIMIT ?"
        )
        rows = conn.execute(sql, (*ch_params, max(int(limit) * 4, 20))).fetchall()
        picked = []
        for rid, eid, raw, kind, ess in rows:
            if str(kind or "dialogue").strip().lower() in ("doc", "docs", "document", "code", "log", "file"):
                continue
            if str(raw or "").startswith("[archived]"):
                continue
            q, a = parse_qa(raw, ess, whole=True)
            if not q and not a:
                continue
            entry = {"rowid": int(rid), "event_id": _short_eid(eid), "q": _clip(q, 500)}
            if a:
                entry["a"] = _clip(a, 500)
            picked.append(entry)
            if len(picked) >= int(limit):
                break
        picked.reverse()
        return picked
    except Exception:
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def build_light_pack(uid, actor="", chain="", duty=None):
    """A few KB: last letter, open board items, last L1, last 5 turns, current duty."""
    board = []
    try:
        from app.summary_package import compact_open_board_items
        board = compact_open_board_items(uid, chain_id=chain or "", limit=8) or []
    except Exception:
        board = []
    accesses = []
    if uid:
        try:
            from app import access_registry as _ar
            _ac = _ar.open_account(uid)
            try:
                accesses = _ar.render_compact(_ac, uid, max_rows=8, max_chars=400).get("items") or []
            finally:
                _ac.close()
        except Exception:
            accesses = []
    pack = {
        "letter": _last_letter(uid, actor, chain),
        "board": board,
        "last_l1": _last_l1(uid, chain),
        "turns": _last_turns(uid, chain, 5),
        "duty": _compact_duty(duty),
    }
    if accesses:
        pack["accesses"] = accesses
    return pack


def _apply_light(obj, uid, actor, chain, session=""):
    duty = obj.get("duty_now") if isinstance(obj.get("duty_now"), dict) else None
    pack = build_light_pack(uid, actor, chain, duty)
    obj["recovery"] = "light"
    obj["recovery_pack"] = pack
    _queue_non_recovery_heavy(obj, uid, session, chain)
    if pack.get("duty"):
        obj["duty_now"] = pack["duty"]
    else:
        obj.pop("duty_now", None)
    for key in _HEAVY:
        obj.pop(key, None)
    obj.pop("step_one", None)
    if str(obj.get("layer_mode") or "").lower() == "step_one":
        obj["layer_mode"] = "light"


def _release_letter(resp):
    """Undo shown_* when this response no longer carries letter_from_past."""
    obj, was_str = _as_dict(resp)
    changed = False
    try:
        from app import l1_letter as _ll
        changed = bool(_ll.release_if_undelivered(obj if isinstance(obj, dict) else None))
    except Exception:
        changed = False
    return obj, was_str, changed


def finish(resp, uid, actor, session, *, step1: bool, detected: bool, light: bool = False, chain: str = "", restart: bool = False):
    """Attach ctx_tag to step 2 (saved), step_one, and the light recovery. Mark a detected compaction."""
    obj, was_str, letter_changed = _release_letter(resp)
    if obj is None or obj.get("error"):
        return resp
    canary_on = enabled()
    if canary_on and restart:
        try:
            restart_ball(uid, actor, session)
        except Exception:
            pass
        obj["compaction_restart"] = True
    is_step_one = bool(obj.get("step_one")) or str(obj.get("layer_mode") or "").lower() == "step_one" \
        or isinstance(obj.get("step_one_context"), dict)
    saved = obj.get("saved")
    is_saved = saved is True or (isinstance(saved, dict) and bool(saved))
    changed = bool(letter_changed)
    if detected and (canary_on or light or is_step_one):
        obj["compaction_detected"] = True
        changed = True
    if light and not is_step_one:
        try:
            _apply_light(obj, uid, actor, chain, session=session)
        except Exception:
            obj["recovery"] = "light"
        changed = True
    if canary_on and ((not step1 and is_saved) or is_step_one or detected or light):
        tag = issue(uid, actor, session)
        if tag:
            obj["ctx_tag"] = tag
            changed = True
    if not canary_on and not changed:
        return resp
    if was_str:
        import json
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return obj
