"""Compaction detection via historical spent-nonce ancestor audit (Design 1)
and out-of-band host-hook compaction pre-arming (Design 3).

Design 1 replaces the legacy ctx_tag "ball":
- Only when Step 2 commits (ok_saved + Step-1 turn_nonce), the server appends a
  row to a bounded 32-turn per-actor ring (`ctx_ring`) linked by `parent_seq`
  (using `last_seal` when provided to isolate parallel conversations).
- Occasionally on Step 1 (every SKV_CTX_AUDIT_EVERY turns, default 3), the
  server picks a random committed ancestor 2+ replies back along the active
  parent chain (within the current epoch, biased toward the oldest post-epoch
  turns so sliding-window compaction is caught) and attaches `ctx_audit`.
- On Step 2, the agent echoes that ancestor's Step-1 `turn_nonce` as
  `audit_nonce`. Matching = context intact. Missing/wrong = compaction likely:
  non-blocking by default (no seal withholding), attaches the full step_one
  pack, restarts the 10-step layer cycle without touching L1/L2 counters,
  clears shown_recent, rearms l1_letter, and advances the epoch.

Design 3 (host-hook telemetry):
- `arm_compaction()` / `consume_compaction()` store a short-TTL pending flag on
  the user's shelf DB when skv_hook.py observes PreCompact / transcript
  compaction, so the next Step 1 upgrades straight to full step_one.

Turn off audit with SKV_CTX_CANARY=0 (also false/off/no).
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import time

RING_CAP = 32
COMPACTION_PENDING_TTL = 900  # 15 minutes
_SEAL_NUM_RX = re.compile(r"#(\d+)")


def enabled() -> bool:
    return os.environ.get("SKV_CTX_CANARY", "1").strip().lower() not in ("0", "false", "off", "no")


def audit_every() -> int:
    try:
        v = int(os.environ.get("SKV_CTX_AUDIT_EVERY", "3") or "3")
    except (TypeError, ValueError):
        v = 3
    return max(1, v)


def _key(actor, session) -> str:
    return (str(actor or "").strip() + "|" + str(session or "").strip())[:200]


def _label(actor) -> str:
    try:
        from app.l1_letter import storage_actor
        return storage_actor(actor) or str(actor or "").strip()
    except Exception:
        return str(actor or "").strip()


def _conn(uid):
    from app import shelves as _sh
    c = _sh.connect(uid)
    c.execute(
        "CREATE TABLE IF NOT EXISTS ctx_ring ("
        "actor TEXT NOT NULL, "
        "seq INTEGER NOT NULL, "
        "seal_n INTEGER NOT NULL DEFAULT 0, "
        "base_ref TEXT NOT NULL DEFAULT '', "
        "preview TEXT NOT NULL DEFAULT '', "
        "nonce TEXT NOT NULL, "
        "parent_seq INTEGER NOT NULL DEFAULT 0, "
        "epoch_seq INTEGER NOT NULL DEFAULT 1, "
        "low_msg INTEGER NOT NULL DEFAULT 0, "
        "ts REAL NOT NULL, "
        "PRIMARY KEY (actor, seq))"
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS ctx_epoch ("
        "actor TEXT PRIMARY KEY, "
        "epoch_seq INTEGER NOT NULL DEFAULT 1, "
        "last_seq INTEGER NOT NULL DEFAULT 0, "
        "last_audit_seq INTEGER NOT NULL DEFAULT 0, "
        "turns_since_audit INTEGER NOT NULL DEFAULT 0, "
        "uses_last_seal INTEGER NOT NULL DEFAULT 0, "
        "updated_at REAL NOT NULL)"
    )
    ecols = {str(r[1]) for r in c.execute("PRAGMA table_info(ctx_epoch)").fetchall()}
    if "uses_last_seal" not in ecols:
        c.execute("ALTER TABLE ctx_epoch ADD COLUMN uses_last_seal INTEGER NOT NULL DEFAULT 0")
        c.commit()
    c.execute(
        "CREATE TABLE IF NOT EXISTS ctx_compaction_pending ("
        "scope TEXT PRIMARY KEY, "
        "seq INTEGER NOT NULL DEFAULT 0, "
        "source TEXT NOT NULL DEFAULT '', "
        "armed_at REAL NOT NULL)"
    )
    return c


def parse_seal_number(raw) -> int:
    """Extract integer seal number from '#134', '134', or a full seal line."""
    s = str(raw or "").strip()
    if not s:
        return 0
    m = _SEAL_NUM_RX.search(s)
    if m:
        try:
            return int(m.group(1))
        except (TypeError, ValueError):
            return 0
    if s.isdigit():
        return int(s)
    return 0


def _get_epoch(c, key: str):
    row = c.execute(
        "SELECT epoch_seq, last_seq, last_audit_seq, turns_since_audit, COALESCE(uses_last_seal, 0) "
        "FROM ctx_epoch WHERE actor=?",
        (key,),
    ).fetchone()
    if not row:
        return 1, 0, 0, 0, 0
    return int(row[0] or 1), int(row[1] or 0), int(row[2] or 0), int(row[3] or 0), int(row[4] or 0)


def _put_epoch(c, key: str, epoch_seq: int, last_seq: int, last_audit_seq: int, turns_since_audit: int, uses_last_seal: int = 0):
    c.execute(
        "INSERT OR REPLACE INTO ctx_epoch "
        "(actor, epoch_seq, last_seq, last_audit_seq, turns_since_audit, uses_last_seal, updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (key, int(epoch_seq), int(last_seq), int(last_audit_seq), int(turns_since_audit), int(uses_last_seal), time.time()),
    )


def advance_epoch(uid, actor, session) -> int:
    """Start a fresh audit epoch after compaction/step_one recovery."""
    if not enabled() or not uid:
        return 0
    key = _key(_label(actor), session)
    try:
        c = _conn(uid)
        try:
            _ep, last_seq, _la, _tsa, uls = _get_epoch(c, key)
            new_epoch = last_seq + 1
            _put_epoch(c, key, new_epoch, last_seq, last_seq, 0, uls)
            c.commit()
            return new_epoch
        finally:
            c.close()
    except Exception:
        return 0


def record_commit(
    uid,
    actor,
    session,
    *,
    seal_n: int = 0,
    base_ref: str = "",
    preview: str = "",
    nonce: str = "",
    last_seal: str = "",
    low_msg: bool = False,
    audited: bool = False,
) -> int:
    """Record a committed turn (Step 2 saved with a Step-1 turn_nonce) in the ancestor ring.

    Aborted or un-saved Step-1 calls never enter the ring.
    """
    n_str = str(nonce or "").strip()
    if not enabled() or not uid or not n_str:
        return 0
    key = _key(_label(actor), session)
    try:
        c = _conn(uid)
        try:
            epoch_seq, last_seq, last_audit_seq, turns_since_audit, uses_last_seal = _get_epoch(c, key)
            ls_n = parse_seal_number(last_seal)
            if ls_n > 0:
                uses_last_seal = 1
                prow = c.execute(
                    "SELECT seq FROM ctx_ring WHERE actor=? AND seal_n=? ORDER BY seq DESC LIMIT 1",
                    (key, ls_n),
                ).fetchone()
                parent_seq = int(prow[0]) if prow else 0
            elif uses_last_seal:
                # This client links turns via last_seal; an empty last_seal starts a new parallel branch.
                parent_seq = 0
            else:
                parent_seq = last_seq
            new_seq = last_seq + 1
            c.execute(
                "INSERT OR REPLACE INTO ctx_ring "
                "(actor, seq, seal_n, base_ref, preview, nonce, parent_seq, epoch_seq, low_msg, ts) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    key,
                    new_seq,
                    int(seal_n or 0),
                    str(base_ref or "")[:64],
                    _clip(preview, 60),
                    n_str,
                    int(parent_seq),
                    int(epoch_seq),
                    1 if low_msg else 0,
                    time.time(),
                ),
            )
            # Prune ring to RING_CAP most recent rows for this actor/session
            c.execute(
                "DELETE FROM ctx_ring WHERE actor=? AND seq NOT IN ("
                "SELECT seq FROM ctx_ring WHERE actor=? ORDER BY seq DESC LIMIT ?)",
                (key, key, RING_CAP),
            )
            next_tsa = 0 if audited else (turns_since_audit + 1)
            next_la = new_seq if audited else last_audit_seq
            _put_epoch(c, key, epoch_seq, new_seq, next_la, next_tsa, uses_last_seal)
            c.commit()
            return new_seq
        finally:
            c.close()
    except Exception:
        return 0


def pick_audit(uid, actor, session, *, last_seal: str = "", force: bool = False):
    """Occasionally pick a committed ancestor 2+ replies back along the active parent chain.

    Returns dict {seq, seal_n, msg_ref, preview} or None.
    """
    if not enabled() or not uid:
        return None
    key = _key(_label(actor), session)
    try:
        c = _conn(uid)
        try:
            epoch_seq, _last_seq, _last_audit_seq, turns_since_audit, _uls = _get_epoch(c, key)
            every = audit_every()
            if not force and turns_since_audit < (every - 1):
                return None
            rows = c.execute(
                "SELECT seq, seal_n, base_ref, preview, parent_seq, low_msg "
                "FROM ctx_ring WHERE actor=? ORDER BY seq DESC LIMIT ?",
                (key, RING_CAP),
            ).fetchall()
        finally:
            c.close()
    except Exception:
        return None
    if len(rows) < 2:
        return None
    by_seq = {
        int(r[0]): {
            "seq": int(r[0]),
            "seal_n": int(r[1] or 0),
            "msg_ref": str(r[2] or ""),
            "preview": str(r[3] or ""),
            "parent_seq": int(r[4] or 0),
            "low_msg": bool(r[5]),
        }
        for r in rows
    }
    head_seq = 0
    ls_n = parse_seal_number(last_seal)
    if ls_n > 0:
        for r in rows:
            if int(r[1] or 0) == ls_n:
                head_seq = int(r[0])
                break
    if not head_seq:
        head_seq = int(rows[0][0])

    # Walk parent_seq chain starting from head_seq within current epoch
    chain = []
    seen = set()
    cur = head_seq
    while cur and cur not in seen and cur in by_seq:
        seen.add(cur)
        item = by_seq[cur]
        if item["seq"] < epoch_seq:
            break
        chain.append(item)
        cur = item["parent_seq"]

    # Eligible ancestors must be 2+ replies back from the upcoming turn:
    # chain[0] is 1 reply back (most recent committed turn) -> excluded.
    # chain[1:] are 2+ replies back -> eligible.
    eligible = chain[1:]
    if not eligible:
        return None
    non_low = [x for x in eligible if not x["low_msg"]]
    pool = non_low if non_low else eligible
    # Sort ascending by seq (oldest post-epoch first) and bias toward oldest half
    pool.sort(key=lambda x: x["seq"])
    oldest_k = max(1, min(4, (len(pool) + 1) // 2))
    chosen = secrets.choice(pool[:oldest_k])
    return {
        "seq": chosen["seq"],
        "seal_n": chosen["seal_n"],
        "msg_ref": chosen["msg_ref"],
        "preview": chosen["preview"],
    }


def format_audit_challenge(picked) -> dict:
    """Format the ctx_audit object attached to a Step-1 response."""
    if not isinstance(picked, dict) or not picked.get("seq"):
        return {}
    out = {
        "echo": (
            "Pass that earlier turn's step-1 turn_nonce as audit_nonce on step 2 "
            "(or re-call step 1 with compressed=true now if that raw tool output is gone)."
        ),
    }
    if picked.get("seal_n"):
        out["seal_n"] = int(picked["seal_n"])
    if picked.get("msg_ref"):
        out["msg_ref"] = str(picked["msg_ref"])
    if picked.get("preview"):
        out["preview"] = str(picked["preview"])
    return out


def verify_audit(uid, actor, session, audit_seq: int, audit_nonce: str) -> str:
    """Verify Step-2 audit_nonce against the stored Step-1 turn_nonce for audit_seq.

    Returns 'pass', 'fail', or 'skip' (disabled / no challenge / pruned row).
    """
    if not enabled() or not uid or not audit_seq:
        return "skip"
    key = _key(_label(actor), session)
    try:
        c = _conn(uid)
        try:
            row = c.execute(
                "SELECT nonce FROM ctx_ring WHERE actor=? AND seq=?",
                (key, int(audit_seq)),
            ).fetchone()
        finally:
            c.close()
    except Exception:
        return "skip"
    if not row or not row[0]:
        return "skip"
    expected = str(row[0]).strip()
    got = str(audit_nonce or "").strip()
    if expected and got and len(expected) == len(got) and hmac.compare_digest(expected, got):
        return "pass"
    return "fail"


def _restart_layer_cycle(uid, actor, session, chain=""):
    """Restart the 10-step layer cycle without resetting L1/L2 counters."""
    if not uid:
        return
    # 1) turn_pack layer_base
    try:
        pack_db = (os.environ.get("SKV_TURN_PACK_DB") or "").strip()
        if not pack_db:
            from app.turn_pack.core import pack_db_for_server as _tp_db
            pack_db = _tp_db()
        if pack_db:
            from app.turn_pack.core import _chain_sess, _load_sess, _save_sess
            sess_key = _chain_sess(uid, session or "s", chain or "")
            st, existed = _load_sess(pack_db, uid, sess_key)
            if existed:
                st["layer_base"] = int(st.get("turn") or 0)
                st["last_step_one_at"] = time.time()
                _save_sess(pack_db, uid, sess_key, st)
    except Exception:
        pass
    # 2) profile session cycle base
    try:
        from app import profile as _pf
        sess_k = (session or actor or "").strip()
        if sess_k and _pf.enabled(uid):
            pc = _pf._db(uid)
            try:
                pk = _pf._st_key("cs:" + sess_k, uid, chain or "")
                prev = json.loads(_pf._st(pc, pk, "{}") or "{}")
                if prev:
                    prev["base"] = int(prev.get("n") or 1)
                    _pf._st_set(pc, pk, json.dumps(prev))
            finally:
                pc.close()
    except Exception:
        pass
    # 3) board session cycle base
    try:
        from app import board as _bd
        sess_k = (session or actor or "").strip()
        if sess_k and _bd.shelf_exists(uid):
            bc = _bd._db(uid)
            try:
                bk = _bd._state_key("bs:" + sess_k, uid, chain or "")
                row = bc.execute("SELECT val FROM board_state WHERE key=?", (bk,)).fetchone()
                if row and row[0]:
                    prev = json.loads(row[0])
                    if isinstance(prev, dict):
                        prev["base"] = int(prev.get("n") or 1)
                        bc.execute(
                            "INSERT OR REPLACE INTO board_state(key, val) VALUES (?, ?)",
                            (bk, json.dumps(prev)),
                        )
                        bc.commit()
            finally:
                bc.close()
    except Exception:
        pass


def apply_audit_failure(resp, uid, actor, session, *, chain=""):
    """Non-blocking Step-2 compaction recovery when historical audit_nonce is missing/wrong.

    Preserves the saved draft and seal (no withholding). Attaches the full step_one
    pack + letter_from_past, restarts the layer cycle, clears shown_recent, rearms
    l1_letter, and advances the audit epoch. Does NOT reset L1/L2 counters.
    """
    obj, was_str = _as_dict(resp)
    if not isinstance(obj, dict) or obj.get("error"):
        return resp
    # Clear shown_recent
    try:
        from app.shown_recent import clear as _clear_shown
        _clear_shown(actor or "", chain or "")
    except Exception:
        pass
    # Rearm letter_from_past
    try:
        from app import l1_letter as _ll
        _ll.rearm_reset(uid, actor or "", chain or "")
    except Exception:
        pass
    # Restart 10-step layer cycle without resetting L1/L2 counters
    _restart_layer_cycle(uid, actor or "", session or "", chain=chain or "")
    # Advance audit epoch
    advance_epoch(uid, actor or "", session or "")
    # Attach full step_one pack
    try:
        from app.step_one_pack import attach_step_one
        attach_step_one(obj, {"user": uid or "", "chain": chain or "", "chain_id": chain or ""}, copy_top=False)
    except Exception as _exc:
        print("[ctx_canary] attach_step_one on audit failure skipped: %s: %s" % (type(_exc).__name__, _exc), flush=True)
    obj["step_one"] = True
    obj["compaction_detected"] = True
    obj["compaction_restart"] = True
    obj["audit_failed"] = True
    obj["layer_mode"] = "step_one"
    # Attach latest letter_from_past so the agent receives it immediately
    if "letter_from_past" not in obj:
        try:
            from app import l1_letter as _ll
            prev_let = _ll.prev_for_package(uid, actor or "", chain or "")
            if isinstance(prev_let, dict) and prev_let.get("points"):
                obj["letter_from_past"] = prev_let
                _ll._pin_front(obj, "letter_from_past")
        except Exception:
            pass
    if was_str:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return obj


# ── Design 3: Out-of-band host-hook compaction pre-arming ────────────────────


def arm_compaction(uid, chain: str = "", seq: int = 0, source: str = "") -> bool:
    """Pre-arm compaction_pending on the user's shelf so the next Step 1 gets step_one."""
    if not uid:
        return False
    scope = str(chain or "").strip() or "default"
    try:
        c = _conn(uid)
        try:
            c.execute(
                "INSERT OR REPLACE INTO ctx_compaction_pending (scope, seq, source, armed_at) VALUES (?,?,?,?)",
                (scope, int(seq or 0), str(source or "")[:80], time.time()),
            )
            c.commit()
            return True
        finally:
            c.close()
    except Exception:
        return False


def consume_compaction(uid, chain: str = "", ttl: int = COMPACTION_PENDING_TTL) -> bool:
    """Consume an unexpired host-hook compaction_pending flag for this user/chain."""
    if not uid:
        return False
    ch = str(chain or "").strip()
    scopes = [ch, "default"] if ch else ["default"]
    now = time.time()
    try:
        c = _conn(uid)
        try:
            c.execute("DELETE FROM ctx_compaction_pending WHERE armed_at < ?", (now - max(1, int(ttl)),))
            found = None
            for sc in scopes:
                row = c.execute(
                    "SELECT scope FROM ctx_compaction_pending WHERE scope=? AND armed_at >= ?",
                    (sc, now - max(1, int(ttl))),
                ).fetchone()
                if row:
                    found = str(row[0])
                    break
            if found is not None:
                c.execute("DELETE FROM ctx_compaction_pending WHERE scope=?", (found,))
                c.commit()
                return True
            c.commit()
            return False
        finally:
            c.close()
    except Exception:
        return False


# ── Legacy / shared helpers ──────────────────────────────────────────────────


def check(uid, actor, session, incoming_tag) -> bool:
    """Legacy ctx_tag check (retired in Design 1). Always returns False."""
    del uid, actor, session, incoming_tag
    return False


def _as_dict(resp):
    if isinstance(resp, dict):
        return resp, False
    if isinstance(resp, str):
        try:
            obj = json.loads(resp)
        except Exception:
            return None, False
        return (obj, True) if isinstance(obj, dict) else (None, False)
    return None, False


_HEAVY_LIGHT_STRIP = (
    "step_one_context", "l1_material", "l2_material", "profile_full", "project_view",
    "profile", "profile_digest", "profile_strict", "project_profile",
    "constitution_full", "project_map", "project_map_skeleton", "project_map_text",
    "board", "duties", "summary_due", "open_tails", "recalled", "while_away",
    "inbox", "search_options", "deep_search", "deep_search_call",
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
    for key in _HEAVY_LIGHT_STRIP:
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


def finish(
    resp,
    uid,
    actor,
    session,
    *,
    step1: bool,
    detected: bool,
    light: bool = False,
    chain: str = "",
    restart: bool = False,
):
    """Finalize turn response: release undelivered letter pings, advance epoch on step_one,
    and stamp compaction flags only when real recovery ran. Never emits legacy ctx_tag."""
    obj, was_str, letter_changed = _release_letter(resp)
    if obj is None or obj.get("error"):
        return resp
    obj.pop("_no_step1", None)
    obj.pop("step1_recovery", None)
    is_step_one = (
        bool(obj.get("step_one"))
        or str(obj.get("layer_mode") or "").lower() == "step_one"
        or isinstance(obj.get("step_one_context"), dict)
    )
    changed = bool(letter_changed)
    if restart and is_step_one:
        advance_epoch(uid, actor, session)
        if not obj.get("compaction_restart"):
            obj["compaction_restart"] = True
            changed = True
    if detected and (light or is_step_one):
        obj["compaction_detected"] = True
        changed = True
    if light and not is_step_one:
        try:
            _apply_light(obj, uid, actor, chain, session=session)
        except Exception:
            obj["recovery"] = "light"
        changed = True
    if not changed:
        return resp
    if was_str:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return obj
