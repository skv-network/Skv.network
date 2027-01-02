"""One duty per turn. Most debts gate context after the fourth miss. L1 warns then, and gates at eight.

The server does not write a semantic summary. For an L1 or L2 debt the
packet is the how-to, the verbatim >>> marks, and the source event ids.
The agent sends one text field. The server stitches any missing marks.
"""
import contextvars
import json
import os
import re
import sqlite3

GATE_AT = 4
# L1: warn at the old gate, withhold memory only after eight reminders. Batch stays 15.
L1_FOCUS_AT = 4
L1_GATE_AT = 8
_L1_FOCUS = "FOCUS: write the L1 summary for these steps (up to 15) with turn(l1_summary=...)."


def _gate_at(kind: str) -> int:
    """L1 withholds memory at 8. Every other debt still gates at 4."""
    return L1_GATE_AT if str(kind or "") == "l1" else GATE_AT
URGENT_EVERY = 10
# Old-debt L1 (FIFO backlog past this batch) is offered at most once per 5 turns.
BACKLOG_L1_EVERY = 5
_REQ = contextvars.ContextVar("skv_duty_now_req", default=None)
_STITCHED = contextvars.ContextVar("skv_duty_stitched", default=None)
_RATE_NUDGED = contextvars.ContextVar("skv_duty_rate_nudged", default=None)
_CUBE_ID = re.compile(r"cube_[0-9a-fA-F]{8,}")
_HARVEST_ACKS = ("cube_harvest", "skills_harvest", "skills_none", "skills_skip")

_DROP = ("duties", "profile_duties", "profile_check", "summary_build", "summary_due")
_PRIORITY = {
    "rejected": 1,
    "gate": 2,
    "l1": 3,
    "l2": 3,
    "profile": 4,
    "unsealed": 5,
    "cube": 6,
    "vote": 7,
    "sync": 7,
    "housekeeping": 8,
    "other": 8,
}
_LABEL = {1: "P1", 2: "P2", 3: "P3", 4: "P4", 5: "P5", 6: "P5", 7: "P5", 8: "P5"}


def set_request(**fields):
    return _REQ.set(fields)


def reset_request(token):
    if token is not None:
        try:
            _REQ.reset(token)
        except Exception:
            pass


def request():
    return _REQ.get() or {}


def store_stitched(l1, l2):
    """Remember the text that /remember will store, so the pack checks the same string."""
    _STITCHED.set((str(l1 or ""), str(l2 or "")))


def take_stitched():
    got = _STITCHED.get()
    _STITCHED.set(None)
    return got


def store_rate_nudged(cubes):
    _RATE_NUDGED.set(list(cubes) if cubes is not None else None)


def take_rate_nudged():
    got = _RATE_NUDGED.get()
    _RATE_NUDGED.set(None)
    return got


def ack_to_duty(duty_ack, duty_reason=""):
    """Translate duty_ack + duty_reason into a /remember duty string when valid."""
    raw = str(duty_ack or "").strip().lower()
    if not raw or len(str(duty_reason or "").strip()) < 5:
        return ""
    head, _, tail = raw.partition(":")
    head, tail = head.strip(), tail.strip()
    if head in _HARVEST_ACKS:
        return head
    if head == "cube" and tail in _HARVEST_ACKS:
        return tail
    if head == "cube":
        return "cube_nothing"
    if head == "vote":
        return "vote_nothing"
    try:
        from app.duty_recipes import parse_nothing_exit
        parsed = parse_nothing_exit(duty_ack=raw, duty_reason=duty_reason)
        if parsed and parsed[1]:
            return parsed[2]
    except Exception:
        pass
    if head in ("l1_nothing", "l2_nothing", "sync_nothing", "cleanup_ok", "clean_ok", "housekeeping_ok"):
        return head
    return ""


def default_l2_review(profile_review, l2_edit):
    """Single-field l2_edit uses a default no_changes review when none was sent."""
    if profile_review not in (None, "", [], {}) or not str(l2_edit or "").strip():
        return profile_review
    return {"no_changes": True, "reason": "l2_edit close without open profile candidates"}


def validate_remember_summaries(l1_summary, l2_map):
    """Reject undersized L1 (<40) or L2 (<20) before /remember writes or moves watermarks."""
    l1_text = str(l1_summary or "").strip()
    l2_text = str(l2_map or "").strip()
    l1_error = None
    l2_error = None
    if l1_text and len(l1_text) < 40:
        from app.duty_close import L1_FORM
        l1_error = "l1 text is shorter than 40 characters. Accepted form: " + L1_FORM
        l1_text = ""
    if l2_text and len(l2_text) < 20:
        from app.duty_close import L2_FORM
        l2_error = "l2 text is shorter than 20 characters. Accepted form: " + L2_FORM
        l2_text = ""
    return l1_text, l2_text, l1_error, l2_error


def stitch_marks(text, marks):
    """Append every verbatim mark the agent's text does not already contain."""
    body = str(text or "").rstrip()
    extra = []
    for mark in marks or []:
        line = str(mark or "").strip()
        if line and line not in body:
            extra.append(line)
    if not extra:
        return body
    if not body:
        return "\n".join(extra)
    return body + "\n" + "\n".join(extra)


def marks_for(user, source_ids, events_db=""):
    try:
        from app.turn_pack import _raw_mark_text
        from app.t89_rules import critical_marks
        if isinstance(source_ids, (list, tuple)):
            raw_ids = list(source_ids)
        else:
            raw_ids = [x for x in str(source_ids or "").replace(",", " ").split() if x]
        return critical_marks(_raw_mark_text(user, raw_ids, events_db=events_db))
    except Exception:
        return []


def _qa_whole(raw):
    """User and answer text, uncut. Whitespace inside a side is kept."""
    text = str(raw or "").strip()
    if not text:
        return "", ""
    m = re.search(
        r"(?is)^\s*(?:user|u|q)\s*:\s*(.*?)(?:\n+\s*(?:assistant|ai|agent|bot|a)\s*:\s*(.*))?$",
        text,
    )
    if m:
        return (m.group(1) or "").strip(), (m.group(2) or "").strip()
    parts = [p.strip() for p in text.split("\n") if p.strip()]
    if len(parts) >= 2:
        return parts[0], "\n".join(parts[1:])
    return text, ""


def _turn_from_raw(eid, raw):
    sid = str(eid or "").split("::")[-1].strip()
    user, answer = _qa_whole(raw)
    item = {"event_id": sid, "text": str(raw or "")}
    if user:
        item["user"] = user
    if answer:
        item["answer"] = answer
    return item


def uncovered_window(user, level=1, events_db="", chain_id=None):
    """(event_ids, marks, turns) for the uncovered window.

    L1 turns are the raw user + answer texts, whole, oldest first, at most 15.
    L2 turns are the uncovered L1 summaries, whole. Ids stay for the watermark.
    """
    path = str(events_db or "").strip()
    if not path and user:
        try:
            from app.memory_v2 import db_path
            cand = db_path(user)
            if cand and os.path.isfile(cand):
                path = cand
        except Exception:
            path = ""
    if not path or not os.path.isfile(path):
        return [], [], []
    try:
        from app.t89_rules import critical_marks
        from app.turn_pack import mark_lines_from_raw
        c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True, timeout=3)
        try:
            if int(level or 1) == 2:
                scope = None
                if chain_id and str(chain_id).strip() and str(chain_id).strip() != "session":
                    try:
                        from app import memory_lines as _ml
                        scope = _ml.chain_scope(c, None, user or "", str(chain_id).strip())
                    except Exception:
                        scope = None
                after = 0
                try:
                    l2c = {r[1] for r in c.execute("PRAGMA table_info(summary_l2_blocks)").fetchall()}
                    pk_col = "period_key" if "period_key" in l2c else "''"
                    fr_col = "from_rowid" if "from_rowid" in l2c else "NULL"
                    ch_col = "chain_id" if "chain_id" in l2c else "''"
                    for fr2, to2, src2, pk2, ch2 in c.execute(
                        "SELECT %s, to_rowid, source, %s, %s FROM summary_l2_blocks WHERE source IN ('agent')" % (fr_col, pk_col, ch_col)
                    ).fetchall():
                        if scope is not None and not scope["summary_visible"]("l2", "%s:%s" % (src2 or "", pk2 or ""), fr2, to2, ch2):
                            continue
                        if to2 and int(to2) > after:
                            after = int(to2)
                except sqlite3.Error:
                    after = 0
                l1_texts = []
                try:
                    l1c = {r[1] for r in c.execute("PRAGMA table_info(summary_l1)").fetchall()}
                    ch1_col = "chain_id" if "chain_id" in l1c else "''"
                    for sid1, fr1, to1, txt1, ch1 in c.execute(
                        "SELECT session_id, from_rowid, to_rowid, summary_text, %s FROM summary_l1 WHERE COALESCE(to_rowid, 0) > ? ORDER BY rowid LIMIT 40" % ch1_col,
                        (after,),
                    ).fetchall():
                        if scope is not None and not scope["summary_visible"]("l1", sid1, fr1, to1, ch1):
                            continue
                        if txt1:
                            l1_texts.append(txt1)
                except sqlite3.Error:
                    l1_texts = []
                ids, raw_parts = [], list(l1_texts)
                try:
                    rows = c.execute(
                        "SELECT rowid, event_id, raw_dialogue FROM event_metadata WHERE rowid > ? ORDER BY rowid LIMIT ?",
                        (after, 80),
                    ).fetchall()
                    for rid, eid, raw in rows:
                        if scope is not None and int(rid) not in scope["allowed_rowids"]:
                            continue
                        sid = str(eid or "").split("::")[-1].strip()
                        if sid:
                            ids.append(sid)
                        if raw:
                            mline = mark_lines_from_raw(raw)
                            if mline:
                                raw_parts.append(mline)
                except sqlite3.Error:
                    pass
                summaries = [{"text": str(t)} for t in l1_texts if str(t or "").strip()]
                return list(dict.fromkeys(ids)), critical_marks("\n".join(raw_parts)), summaries
            else:
                from app.summary_package import find_uncovered_l1_rows, L1_MAX_TURNS
                uncov = find_uncovered_l1_rows(c, chain_id=chain_id)[:L1_MAX_TURNS]
                ids, raw_parts, turns = [], [], []
                for _rid, eid, _tstr, raw, _ess in uncov:
                    sid = str(eid or "").split("::")[-1].strip()
                    if sid:
                        ids.append(sid)
                    body = str(raw or _ess or "")
                    if body:
                        mline = mark_lines_from_raw(body)
                        if mline:
                            raw_parts.append(mline)
                        turns.append(_turn_from_raw(eid, body))
                return list(dict.fromkeys(ids)), critical_marks("\n".join(raw_parts)), turns
        finally:
            c.close()
    except Exception:
        return [], [], []


def context_duties(user, chain_id="", actor_id="", key_id="", session_id="", events_db="", shared_db=""):
    """Collect open DB-backed duties (summary_due L1/L2, vote/rate_missed, cube_harvest) for Step 1 context turns."""
    out = {}
    if not user:
        return out
    duties = []
    path = str(events_db or "").strip()
    if not path:
        try:
            from app.memory_v2 import db_path
            cand = db_path(user)
            if cand and os.path.isfile(cand):
                path = cand
        except Exception:
            path = ""
    _resolved_actor = ""
    _resolved_key = str(key_id or "").strip()
    if actor_id and path and os.path.isfile(path):
        try:
            _rc = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True, timeout=3)
            try:
                _cand = str(actor_id).strip()
                # If caller passed an agent_token instead of actor_id, resolve it via room agents table
                # BEFORE compute_summary_due so prev_letter lookup uses the agent's canonical name.
                try:
                    from app.room.identity import token_hash as _room_th
                    _th = _room_th(_cand)
                    _ar = _rc.execute(
                        "SELECT name, key_id FROM agents WHERE token_hash=? LIMIT 1",
                        (_th,),
                    ).fetchone()
                    if _ar and _ar[0]:
                        _resolved_actor = str(_ar[0]).strip()
                        if not _resolved_key and _ar[1]:
                            _resolved_key = str(_ar[1]).strip()
                except Exception:
                    pass
                if not _resolved_actor:
                    _resolved_actor = _cand
            finally:
                _rc.close()
        except Exception:
            pass
    _effective_actor = _resolved_actor or str(actor_id or "").strip()
    if path and os.path.isfile(path):
        try:
            from app.summary_package import compute_summary_due
            if _effective_actor:
                c = sqlite3.connect(path, timeout=5)
            else:
                c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True, timeout=3)
            try:
                due, _eff_nl1 = compute_summary_due(
                    c, user, chain_id=chain_id or "", actor_id=_effective_actor, l1_just_ok=False,
                )
            finally:
                c.close()
            if due:
                out["summary_due"] = due
                _pkg = due.get("l1_package") if isinstance(due.get("l1_package"), dict) else {}
                _pending = int(due.get("l1_pending") or 0)
                # Debt is anything past one fresh batch. The duty itself carries
                # the oldest raw batch (not only ids) plus the previous L1 and letter.
                if _pending > 15 or _pkg.get("backlog"):
                    _l1_item = {
                        "id": "l1_overdue",
                        "kind": "summary",
                        "do": due.get("l1"),
                        "source_event_ids": due.get("l1_source_event_ids"),
                    }
                    if _pkg.get("turns"):
                        _l1_item["turns"] = _pkg.get("turns")
                    if _pkg.get("instruction"):
                        _l1_item["l1_instruction"] = _pkg.get("instruction")
                        _l1_item["do"] = _pkg.get("instruction")
                    if _pkg.get("prev_l1"):
                        _l1_item["prev_l1"] = _pkg.get("prev_l1")
                    if _pkg.get("prev_letter"):
                        _l1_item["letter"] = _pkg.get("prev_letter")
                    duties.append(_l1_item)
        except Exception:
            pass
    sp = str(shared_db or os.environ.get("SKV_SHARED_DB") or "/data/skv/metadata_store/shared_master.db").strip()
    if sp and os.path.isfile(sp):
        try:
            from app import cubes_v2 as _cv2
            dc = sqlite3.connect(sp, timeout=5)
            try:
                _cv2.ensure(dc)
                hints = _cv2.duty_hints(dc, user) or []
                rate_just = list(_cv2.take_rate_just())
                rate_notes = [h for h in hints if isinstance(h, str) and h.startswith("• RATE")]
                rate_missed = _cv2.rate_missed_duty(dc, user)
                dc.commit()
            finally:
                dc.close()
            if rate_missed:
                duties.insert(0, rate_missed)
            if rate_notes:
                duties.extend(rate_notes)
            if rate_just:
                out["rate_nudged_now"] = rate_just
                store_rate_nudged(rate_just)
        except Exception:
            pass
    if _resolved_actor and path and os.path.isfile(path):
        try:
            _rc = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True, timeout=3)
            try:
                from app.room import skills_harvest as _sh
                _hnote = _sh.context_note(
                    _rc, _resolved_key, _resolved_actor, user_id=user, shared_db=sp or None,
                )
                if _hnote:
                    _hitem = _sh.duty_item(_hnote)
                    if _hitem:
                        duties.append(_hitem)
                        out["cube_harvest"] = _hitem
            finally:
                _rc.close()
        except Exception:
            pass
    if not _resolved_actor:
        try:
            from app import cube_harvest as _ch
            ch = _ch.due(user, "turn")
            if isinstance(ch, dict) and ch.get("cube_harvest"):
                duties.append(ch["cube_harvest"])
                out["cube_harvest"] = ch["cube_harvest"]
        except Exception:
            pass
    if duties:
        out["duties"] = duties
    return out


def _ids_present(source_ids):
    if isinstance(source_ids, (list, tuple)):
        return any(str(x or "").strip() for x in source_ids)
    return bool(str(source_ids or "").strip())


def prepare_summaries(user, l1, l2, source_ids, session="", db="", events_db=""):
    """The agent's text, with every known >>> mark stitched in. No server draft."""
    req = request()
    edit1 = str(req.get("l1_edit") or "").strip()
    edit2 = str(req.get("l2_edit") or "").strip()
    body1 = edit1 or str(l1 or "").strip()
    body2 = edit2 or str(l2 or "").strip()
    if not body1 and not body2:
        return "", ""
    if _ids_present(source_ids):
        marks = marks_for(user, source_ids, events_db) if events_db else marks_for(user, source_ids)
        out1 = stitch_marks(body1, marks) if body1 else ""
        out2 = stitch_marks(body2, marks) if body2 else ""
        return out1, out2
    frozen = []
    try:
        from app.turn_pack import _DEFAULT_DB, _l1_freeze_load
        path = db or os.environ.get("SKV_TURN_PACK_DB") or ""
        if not path and os.path.isdir(os.path.dirname(_DEFAULT_DB)):
            path = _DEFAULT_DB
        frozen = _l1_freeze_load(path, user, session or "s") or []
    except Exception:
        frozen = []
    marks1, marks2 = [], []
    if body1:
        if frozen:
            marks1 = marks_for(user, frozen, events_db) if events_db else marks_for(user, frozen)
        if not marks1:
            w1_ids, w1_marks, _w1_turns = uncovered_window(user, 1, events_db=events_db)
            marks1 = w1_marks or ((marks_for(user, w1_ids, events_db) if events_db else marks_for(user, w1_ids)) if w1_ids else [])
    if body2:
        if frozen:
            marks2 = list(marks_for(user, frozen, events_db) if events_db else marks_for(user, frozen))
        w2_ids, w2_marks, _w2_turns = uncovered_window(user, 2, events_db=events_db)
        for mk in w2_marks:
            if mk not in marks2:
                marks2.append(mk)
        if not w2_marks and w2_ids:
            for mk in (marks_for(user, w2_ids, events_db) if events_db else marks_for(user, w2_ids)):
                if mk not in marks2:
                    marks2.append(mk)
    # Stitch only into text the agent actually sent. An empty side stays empty.
    out1 = stitch_marks(body1, marks1) if body1 else ""
    out2 = stitch_marks(body2, marks2) if body2 else ""
    return out1, out2


def _yes(value):
    if value is True:
        return True
    return str(value or "").strip().lower() in ("1", "true", "yes", "all")


def _action_ok(value):
    text = str(value or "").strip().lower()
    return text in ("ok", "accept", "yes", "1", "true")


def _directive(message):
    try:
        from app.turn_diet17 import is_directive
        return bool(is_directive(message or ""))
    except Exception:
        words = str(message or "").lower().split()
        return any(w in ("стоп", "откат", "stop", "rollback", "отмена") for w in words)


def _prohibition(fact):
    if isinstance(fact, dict):
        if str(fact.get("kind") or "") == "prohibition":
            return True
        text = str(fact.get("fact") or fact.get("text") or fact.get("line") or "")
    else:
        text = str(fact or "")
    low = text.lower()
    return "must_not" in low or low.startswith("never ") or "prohibition" in low


def _blob(duty):
    if isinstance(duty, str):
        return duty
    if isinstance(duty, dict):
        return " ".join(str(duty.get(k) or "") for k in ("id", "kind", "do", "note", "text", "signal"))
    return ""


def _kind_of(duty):
    if isinstance(duty, dict):
        did = str(duty.get("id") or duty.get("kind") or "").strip().lower()
        if did in ("duty_rules", "duties_more"):
            return "other"
    else:
        did = ""
    blob = (_blob(duty) + " " + did).lower().strip()
    if blob.startswith(("rule ", "duty_rules_unchanged", "{'id': 'duty_rules'", '{"id": "duty_rules"')):
        return "other"
    if did in ("missed_turns", "unsealed_gap") or "unsealed" in blob or "missed_turns" in blob:
        return "unsealed"
    if "profile" in blob:
        return "profile"
    if did in ("sync", "while_away", "handoff") or "while_away" in blob or "handoff" in blob:
        return "sync"
    if did in ("l2", "l2_summary") or ("l2" in blob and "l1" not in blob):
        return "l2"
    if did in ("l1", "l1_overdue", "summary_due") or "l1" in blob or "summary_due" in blob:
        return "l1"
    if "vote" in blob or "• rate:" in blob or blob.lstrip().startswith("rate:"):
        return "vote"
    if "cube" in blob:
        return "cube"
    if did in ("housekeeping", "clean", "cleanup") or "housekeeping" in blob or "cleanup_ok" in blob or "clean_ok" in blob:
        return "housekeeping"
    return "other"


def _ids_of(raw):
    if isinstance(raw, (list, tuple)):
        return [str(x).split("::")[-1] for x in raw if str(x).strip()]
    return [x.split("::")[-1] for x in str(raw or "").replace(",", " ").split() if x and x != "<ev ids>"]


def _how(level):
    try:
        from app.t89_rules import summary_steps
        return summary_steps(level)
    except Exception:
        return ["Copy every >>> mark verbatim.", "Send your own text in l2_edit or l1_summary."]


def author_cube(explicit=""):
    if str(explicit or "").strip():
        return str(explicit).strip()
    try:
        from app.cube_harvest import CUBE_ID, latest_cube_id
        from app.t89_rules import AUTHOR_CUBE
        live = latest_cube_id(AUTHOR_CUBE)
        # A failed lookup returns the harvest cube, not the author cube.
        if not live or live == CUBE_ID:
            return AUTHOR_CUBE
        return live
    except Exception:
        return "cube_2e1639aa7e1e"


def _sync_sig(resp):
    if not isinstance(resp, dict):
        return ""
    away = resp.get("while_away")
    if not away:
        return ""
    ids = _ids_of(resp.get("while_away_ids") or "")
    if ids:
        return "ids:" + ",".join(ids[:12])
    s = " ".join(str(away).split())[:160]
    return "txt:" + s if s else ""


def _window_suppressed(state, kind, sig):
    nothing_until = state.get("nothing_until") if isinstance(state.get("nothing_until"), dict) else {}
    supp = nothing_until.get(kind) if isinstance(nothing_until.get(kind), dict) else {}
    if not supp or not sig:
        return False
    turn_now = int(state.get("turn") or 0)
    return turn_now < int(supp.get("until") or 0) and str(supp.get("sig") or "") == str(sig)


def _l1_old_debt(due, item=None):
    """True when this L1 is the FIFO backlog, not a fresh 10-15 window."""
    pkg = {}
    if isinstance(due, dict) and isinstance(due.get("l1_package"), dict):
        pkg = due["l1_package"]
    elif isinstance(item, dict) and isinstance(item.get("l1_package"), dict):
        pkg = item["l1_package"]
    if pkg.get("backlog"):
        return True
    if isinstance(due, dict) and int(due.get("l1_pending") or 0) > 15:
        return True
    if isinstance(item, dict) and str(item.get("id") or "") == "l1_overdue":
        return True
    return False


def _backlog_l1_quiet(state, second_turn=False):
    """Hold an old-debt L1 until 5 turns after it was last offered.

    The save that follows the context call of this same counted turn still
    carries the batch. The agent writes L1 on that save.
    """
    last = int((state or {}).get("l1_backlog_at") or 0)
    if not last:
        return False
    turn_now = int((state or {}).get("turn") or 0)
    if second_turn and turn_now == last:
        return False
    return turn_now - last < BACKLOG_L1_EVERY


def _l1_material(pkg):
    """Raw window the agent summarizes. Not a search hit and not a server draft."""
    if not isinstance(pkg, dict):
        return None
    turns = [t for t in (pkg.get("turns") or []) if isinstance(t, dict)]
    ids = [str(x) for x in (pkg.get("source_event_ids") or []) if str(x or "").strip()]
    if not turns or not ids:
        return None
    out = {
        "turns": turns,
        "source_event_ids": ids,
        "instruction": str(pkg.get("instruction") or ""),
        "pending_total": pkg.get("pending_total"),
        "backlog": bool(pkg.get("backlog")),
    }
    if pkg.get("prev_l1"):
        out["prev_l1"] = pkg.get("prev_l1")
    if pkg.get("prev_letter"):
        out["letter"] = pkg.get("prev_letter")
    return out


def _l2_author_cube_pack(explicit=""):
    """Short cube-of-cubes + full ready-to-fill template attached to every L2 duty."""
    try:
        from app.cubes_v2 import author_cube_pack
        return author_cube_pack(author_cube(explicit))
    except Exception:
        return None


def _l2_material(due):
    if not isinstance(due, dict):
        return None
    pkg = due.get("l2_package") if isinstance(due.get("l2_package"), dict) else None
    rows = list(pkg.get("l1_summaries") or []) if pkg else []
    ids = list(pkg.get("source_l1_ids") or []) if pkg else []
    instruction = str(pkg.get("instruction") or "") if pkg else ""
    prev = pkg.get("prev_l2") if pkg else None
    prev_letter = pkg.get("prev_letter") if pkg else None
    if not rows:
        rows = list(due.get("l2_rows") or [])
        ids = _ids_of(due.get("l2_source_l1_ids") or due.get("l2_source_event_ids") or "")
        instruction = str(due.get("l2_instruction") or instruction or "")
        prev = due.get("prev_l2") or prev
        prev_letter = due.get("prev_letter") or prev_letter
    if not rows:
        return None
    out = {"l1_summaries": rows, "source_l1_ids": ids, "instruction": instruction}
    if prev:
        out["prev_l2"] = prev
    if prev_letter:
        out["letter"] = prev_letter
    ac = _l2_author_cube_pack()
    if ac:
        out["author_cube"] = ac
    return out


def publish_summary_material(resp, state, second_turn=False, skip_kind=""):
    """Copy the raw L1/L2 window onto the response on a delivery slot.

    l1_material / l2_material is the single canonical place for the raw turns,
    previous L1/L2, and letter (both on step 1 and on step 2 saves).
    """
    if not isinstance(resp, dict):
        return
    resp.pop("l1_draft", None)
    due = resp.get("summary_due") if isinstance(resp.get("summary_due"), dict) else {}
    try:
        from app.summary_package import L1_MIN_TURNS as _L1_MIN
    except Exception:
        _L1_MIN = 10
    pend = due.get("l1_pending")
    below = pend is not None and int(pend or 0) < int(_L1_MIN)
    quiet = _l1_old_debt(due) and _backlog_l1_quiet(state, second_turn=second_turn)
    pkg = due.get("l1_package") if isinstance(due.get("l1_package"), dict) else None
    mat = _l1_material(pkg) if (pkg and not below and not quiet and skip_kind != "l1") else None
    if mat:
        resp["l1_material"] = mat
        if mat.get("letter") and not resp.get("letter_from_past"):
            resp["letter_from_past"] = mat["letter"]
    else:
        resp.pop("l1_material", None)
    l2 = _l2_material(due) if skip_kind != "l2" else None
    if l2:
        resp["l2_material"] = l2
        if l2.get("letter") and not resp.get("letter_from_past"):
            resp["letter_from_past"] = l2["letter"]
    else:
        resp.pop("l2_material", None)


def _hold_l1_raw(resp):
    """Between the 5-turn slots, do not repeat the raw batch. The short due line stays."""
    if not isinstance(resp, dict):
        return
    due = resp.get("summary_due")
    if isinstance(due, dict) and isinstance(due.get("l1_package"), dict):
        pkg = dict(due["l1_package"])
        pkg.pop("turns", None)
        due = dict(due)
        due["l1_package"] = pkg
        due["l1_raw_held"] = True
        resp["summary_due"] = due
    duties = resp.get("duties")
    if isinstance(duties, list):
        resp["duties"] = [
            d for d in duties
            if not (isinstance(d, dict) and d.get("id") == "l1_overdue" and d.get("turns"))
        ]


def collect(resp, state):
    """Open debts, highest priority first. The packet is mechanical, not a summary."""
    resp = resp if isinstance(resp, dict) else {}
    state = state or {}
    items = []
    due = resp.get("summary_due") if isinstance(resp.get("summary_due"), dict) else {}
    built = resp.get("summary_build") if isinstance(resp.get("summary_build"), dict) else {}
    marks = list(built.get("marks") or [])
    ideas = list(built.get("key_ideas") or [])
    ids = _ids_of(due.get("l1_source_event_ids") or built.get("source_event_ids") or "")
    l1_pkg = due.get("l1_package") if isinstance(due.get("l1_package"), dict) else None
    l1_ids = list(l1_pkg.get("source_event_ids") or []) if l1_pkg else ids
    l1_sig = ",".join(l1_ids)
    try:
        from app.summary_package import L1_MIN_TURNS as _L1_MIN
    except Exception:
        _L1_MIN = 10
    _l1_pend = due.get("l1_pending")
    _l1_below = _l1_pend is not None and int(_l1_pend or 0) < int(_L1_MIN)
    _l1_quiet = _l1_old_debt(due) and _backlog_l1_quiet(state)
    if (due.get("l1") or due.get("l1_pending") or l1_pkg) and l1_ids and not _l1_below and not _l1_quiet and not _window_suppressed(state, "l1", l1_sig):
        l1_item = {
            "kind": "l1", "id": "l1", "marks": marks, "key_ideas": ideas,
            "source_event_ids": l1_ids,
            "how": _how(1),
            "do": (l1_pkg.get("instruction") if l1_pkg and l1_pkg.get("instruction")
                   else "turn(l1_summary=\"<your stages>\") — the server stitches every >>> mark"),
        }
        if l1_pkg:
            l1_item["l1_package"] = l1_pkg
            if l1_pkg.get("prev_letter"):
                l1_item["letter"] = l1_pkg.get("prev_letter")
            if _l1_old_debt(due):
                # The agent closes this id. The raw batch lives on the duty.
                l1_item["id"] = "l1_overdue"
                if l1_pkg.get("turns"):
                    l1_item["turns"] = list(l1_pkg.get("turns") or [])
                if l1_pkg.get("prev_l1"):
                    l1_item["prev_l1"] = l1_pkg.get("prev_l1")
        items.append(l1_item)
    l2_pkg = due.get("l2_package") if isinstance(due.get("l2_package"), dict) else None
    l2_ids = _ids_of(due.get("l2_source_l1_ids") or due.get("l2_source_event_ids") or due.get("l1_source_event_ids") or built.get("source_event_ids") or "")
    l2_sig = ",".join(l2_ids)
    if (due.get("l2") or l2_pkg or (built.get("level") == 2 and not built.get("ok"))) and not _window_suppressed(state, "l2", l2_sig):
        l2_item = {
            "kind": "l2", "id": "l2", "marks": marks, "key_ideas": ideas,
            "source_event_ids": list(l2_pkg.get("source_l1_ids") or []) if l2_pkg else (l2_ids or ids),
            "how": _how(2),
            "do": (l2_pkg.get("instruction") if l2_pkg and l2_pkg.get("instruction")
                   else "turn(l2_edit=\"<your text>\") — the server stitches every >>> mark"),
        }
        if l2_pkg:
            l2_item["l2_package"] = l2_pkg
            if l2_pkg.get("prev_letter"):
                l2_item["letter"] = l2_pkg.get("prev_letter")
        elif due.get("l2_rows"):
            # Cached turns drop l2_package. The rows stay so the duty is not ids-only.
            l2_item["l2_rows"] = list(due.get("l2_rows") or [])
            if due.get("prev_l2"):
                l2_item["prev_l2"] = due.get("prev_l2")
            if due.get("prev_letter"):
                l2_item["letter"] = due.get("prev_letter")
            if due.get("l2_instruction"):
                l2_item["do"] = due.get("l2_instruction")
        items.append(l2_item)
    for row in resp.get("profile_duties") or []:
        if not isinstance(row, dict):
            continue
        pitem = {
            "kind": "profile",
            "id": row.get("id") or "profile",
            "duty_kind": row.get("kind") or "",
            "do": row.get("do") or "",
            "row_ids": list(row.get("ids") or []),
            "rules": list(row.get("rules") or []),
            "event_id": row.get("event_id") or "",
            "signal": row.get("signal") or "",
            "text": row.get("text") or "",
            "how": list(row.get("how") or []) or [
                'One profile op per row: {"op":"confirm","id":"prof:p_...","duty_id":"pd_..."}, '
                '{"op":"retract","id":"prof:p_...","duty_id":"pd_...","reason":">=5 chars"}, '
                'or {"op":"dismiss","duty_id":"pd_...","reason":">=10 chars"}.'
            ],
        }
        if not _profile_actionable(pitem):
            continue
        items.append(pitem)
    cube = resp.get("cube") if isinstance(resp.get("cube"), dict) else {}
    if cube.get("cube_id"):
        cid = str(cube["cube_id"])
        items.append({
            "kind": "vote", "id": "vote", "cube_id": cid,
            "do": "cube_vote(cube_id=\"%s\") or duty=vote_nothing with a reason" % cid,
            "how": ["Say whether the cube you just used was right."],
        })
    for duty in resp.get("duties") or []:
        if isinstance(duty, dict) and str(duty.get("id") or "").strip().lower() in ("duty_rules", "duties_more"):
            continue
        if isinstance(duty, str) and duty.strip().lower().startswith(("rule ", "duty_rules_unchanged", "{'id': 'duty_rules'", '{"id": "duty_rules"')):
            continue
        kind = _kind_of(duty)
        if kind == "vote" and cube.get("cube_id"):
            continue
        item = {"kind": kind, "id": kind}
        if isinstance(duty, dict):
            item["id"] = duty.get("id") or duty.get("duty") or kind
            if duty.get("do"):
                item["do"] = duty["do"]
            if duty.get("n") is not None:
                item["n"] = duty["n"]
            if duty.get("refs"):
                item["refs"] = duty["refs"]
            if duty.get("ids"):
                item["row_ids"] = list(duty["ids"])
            if duty.get("rules"):
                item["rules"] = list(duty["rules"])
            if duty.get("event_id"):
                item["event_id"] = duty["event_id"]
            if duty.get("signal"):
                item["signal"] = duty["signal"]
            if duty.get("text"):
                item["text"] = duty["text"]
            if duty.get("how"):
                item["how"] = list(duty["how"]) if isinstance(duty["how"], list) else [str(duty["how"])]
            if duty.get("kind"):
                item["duty_kind"] = duty["kind"]
        else:
            item["do"] = " ".join(str(duty).split())[:240]
        if kind == "profile" and not _profile_actionable(item):
            continue
        if kind == "vote" and not item.get("cube_id"):
            found = _CUBE_ID.search(_blob(duty))
            if found:
                item["cube_id"] = found.group(0)
        if kind == "cube" and "author_cube" not in item:
            item["author_cube"] = ""
        if str(item.get("id") or "") == "duty_rules":
            continue
        if kind == "l1":
            if _l1_old_debt(due, duty if isinstance(duty, dict) else None) and _backlog_l1_quiet(state):
                continue
            if any(it.get("kind") == "l1" for it in items):
                continue
            d_ids = _ids_of((duty.get("source_event_ids") if isinstance(duty, dict) else "") or "")
            if not d_ids:
                d_ids = l1_ids
            if not d_ids or _l1_below:
                continue
            item["source_event_ids"] = d_ids
        if not str(item.get("do") or "").strip() and kind != "cube":
            continue
        items.append(item)
    away = resp.get("while_away")
    if away:
        sig = _sync_sig(resp)
        closed = str(state.get("sync_closed_sig") or "")
        closed_turn = int(state.get("sync_closed_turn") or 0)
        turn_now = int(state.get("turn") or 0)
        same = bool(sig) and sig == closed and (turn_now - closed_turn) < 10
        if sig and not same:
            away_ids = _ids_of(resp.get("while_away_ids") or "")
            items.append({
                "kind": "sync",
                "id": "sync",
                "while_away": away if isinstance(away, str) else str(away)[:240],
                "source_event_ids": away_ids,
                "do": 'turn(recap=[{ref,user,answer}]) or turn(duty="sync_nothing", duty_reason="...")',
            })
    rejected = state.get("rejected")
    if isinstance(rejected, dict) and rejected.get("id"):
        rkind = str(rejected.get("kind") or rejected.get("id") or "")
        open_match = next(
            (it for it in items if it.get("kind") == rkind or str(it.get("id")) == str(rejected.get("id"))),
            None,
        )
        if open_match is not None:
            items.append({
                "kind": "rejected",
                "id": rejected.get("id"),
                "do": open_match.get("do") or "fix the missing fields and send the same close again",
                "marks": open_match.get("marks") or [],
                "key_ideas": open_match.get("key_ideas") or [],
                "source_event_ids": open_match.get("source_event_ids") or [],
                "row_ids": open_match.get("row_ids") or [],
                "missing": rejected.get("missing") or [],
                "how": ["The last close was REJECTED. The missing list is exact."],
            })
        else:
            state["rejected"] = None
    gate_kind = str(state.get("gate_kind") or "")
    if gate_kind:
        for item in items:
            if item.get("kind") == gate_kind:
                item["gate_hit"] = True
    return items


def _rank(item, state):
    kind = item.get("kind") or "other"
    if item.get("gate_hit"):
        base = _PRIORITY["gate"]
    else:
        base = _PRIORITY.get(kind, 8)
    reminded = int((state.get("miss") or {}).get(kind) or 0)
    return (base, -reminded)


def pick(items, state):
    if not items:
        return None, 0
    chosen = min(items, key=lambda item: _rank(item, state))
    return chosen, max(0, len(items) - 1)


def _render(item, state, queued, author=""):
    kind = item.get("kind") or "other"
    pri = _PRIORITY["gate"] if item.get("gate_hit") else _PRIORITY.get(kind, 8)
    reminded = int((state.get("miss") or {}).get(kind) or 0)
    draft = {}
    if kind in ("l1", "l2", "rejected"):
        how = list(item.get("how") or _how(2 if kind == "l2" else 1))
        if kind in ("l1", "l2"):
            try:
                from app.summary_package import OPEN_TAILS_HOW as _OTH
                if _OTH not in how:
                    how.append(_OTH)
            except Exception:
                pass
        draft = {
            "how": how,
            "marks": list(item.get("marks") or []),
            "source_event_ids": list(item.get("source_event_ids") or []),
        }
        if item.get("key_ideas"):
            draft["key_ideas"] = list(item.get("key_ideas") or [])
        if kind == "l1" and isinstance(item.get("l1_package"), dict):
            pkg = item["l1_package"]
            draft["mandatory"] = True
            draft["instruction"] = pkg.get("instruction") or ""
            if pkg.get("active_open_tails"):
                draft["active_open_tails"] = list(pkg["active_open_tails"])
            if pkg.get("open_board_items"):
                draft["open_board_items"] = list(pkg["open_board_items"])
        if kind == "l2" and isinstance(item.get("l2_package"), dict):
            pkg = item["l2_package"]
            draft["mandatory"] = True
            draft["source_l1_ids"] = list(pkg.get("source_l1_ids") or [])
            draft["instruction"] = pkg.get("instruction") or ""
            if pkg.get("l2_tail_candidates"):
                draft["l2_tail_candidates"] = list(pkg["l2_tail_candidates"])
            if pkg.get("open_board_items"):
                draft["open_board_items"] = list(pkg["open_board_items"])
        elif kind == "l2" and item.get("l2_rows"):
            draft["mandatory"] = True
            draft["source_l1_ids"] = list(item.get("source_event_ids") or [])
            draft["instruction"] = str(item.get("do") or "")
        if kind == "l2":
            _l2_ac = _l2_author_cube_pack(author)
            if _l2_ac:
                draft["author_cube"] = _l2_ac
    elif kind == "cube":
        cube_id = author_cube(author or item.get("author_cube") or "")
        draft = {"author_cube": cube_id, "how": item.get("how") or ["Follow the author cube, then cube_create."]}
        item = dict(item)
        item["do"] = item.get("do") or (
            ("cube_get(cube_id=\"%s\") then cube_create(..., author_cube=\"%s\") or duty=cube_nothing with a reason"
             % (cube_id, cube_id))
            if str(cube_id or "").strip() else ""
        )
    elif kind == "vote":
        draft = {"cube_id": item.get("cube_id") or "", "how": item.get("how") or ["Vote on the cube you used."]}
    elif kind == "profile":
        draft = {
            "ids": list(item.get("row_ids") or []),
            "how": list(item.get("how") or []) or [
                'Send profile=[{"op":"confirm","id":"prof:p_...","duty_id":"pd_..."}] or '
                'profile=[{"op":"retract","id":"prof:p_...","duty_id":"pd_...","reason":">=5 chars"}] or '
                'profile=[{"op":"dismiss","duty_id":"pd_...","reason":">=10 chars"}].'
            ],
        }
        if item.get("rules"):
            draft["rules"] = list(item.get("rules") or [])
        if item.get("event_id"):
            draft["event_id"] = item["event_id"]
        if item.get("signal"):
            draft["signal"] = item["signal"]
        if item.get("text"):
            draft["text"] = item["text"]
    elif kind == "sync":
        draft = {"how": item.get("how") or ["Cite peer [ev:id@agent] or skip with sync_nothing."]}
        item = dict(item)
        item["do"] = item.get("do") or "turn(recap=[{ref,user,answer}]) or duty=sync_nothing with a reason"
    out = {
        "id": item.get("id") or kind,
        "kind": kind,
        "priority": _LABEL.get(pri, "P5"),
        "reminded": reminded,
        "gate_at": L1_GATE_AT if kind == "l1" else GATE_AT,
        "queued": queued,
        "do": item.get("do") or "",
        "draft": draft,
    }
    try:
        from app.duty_recipes import attach as _recipe_attach
        _recipe_attach(out, item, author=author)
        if not str(out.get("do") or "").strip() and out.get("recipe"):
            out["do"] = str((out["recipe"] or {}).get("how") or "")
    except Exception:
        pass
    if kind == "l1" and isinstance(item.get("l1_package"), dict) and item["l1_package"].get("instruction"):
        out["do"] = str(item["l1_package"]["instruction"])
    elif kind == "l2" and isinstance(item.get("l2_package"), dict) and item["l2_package"].get("instruction"):
        out["do"] = str(item["l2_package"]["instruction"])
    if item.get("n") is not None:
        out["n"] = item["n"]
    if item.get("refs"):
        out["refs"] = item["refs"]
    if item.get("missing"):
        out["missing"] = item["missing"]
    return out


def _err_text(val, fallback):
    if isinstance(val, dict):
        return str(val.get("error") or fallback)[:300]
    return str(val or fallback)[:300]


def _close_result(resp, ctx):
    """What this call tried to close, if it tried. None when the call only read."""
    req = request()
    ctx = ctx or {}
    mode = str(resp.get("mode") or "")
    summary_posted = bool(ctx.get("_summary_posted") or resp.get("_summary_posted"))
    is_context = mode in ("context", "event") or (mode == "recap" and not summary_posted)
    not_saved = (resp.get("saved") is False) or (str(resp.get("verdict") or "") == "revise")
    profile_sent = bool(req.get("profile_sent") or ctx.get("profile_sent"))
    if profile_sent:
        if is_context:
            return None
        applied = resp.get("profile_applied") if isinstance(resp.get("profile_applied"), list) else []
        if applied and not not_saved:
            noop = all(isinstance(a, dict) and a.get("result") == "ACCEPTED_NOOP" for a in applied)
            return {
                "status": "ACCEPTED_NOOP" if noop else "ACCEPTED",
                "id": "profile",
                "kind": "profile",
                "profile_version": resp.get("profile_version") or "",
            }
        errors = resp.get("profile_errors") or []
        ignored = resp.get("profile_ignored") if isinstance(resp.get("profile_ignored"), list) else []
        if errors or ignored:
            missing = []
            for item in ignored:
                if isinstance(item, dict):
                    reason = item.get("reason") or "rejected"
                    missing.append({"field": reason, "hint": reason})
            if not missing:
                missing = [{"field": "profile", "hint": str(errors[0])[:300] if errors else "profile op was not written"}]
            return {"status": "REJECTED", "id": "profile", "kind": "profile", "missing": missing}
        if not_saved:
            return None
    edit2 = str(req.get("l2_edit") or ctx.get("l2_edit") or "").strip()
    edit1 = str(req.get("l1_edit") or ctx.get("l1_edit") or "").strip()
    sum2 = str(req.get("l2_summary") or ctx.get("l2_summary") or "").strip()
    sum1 = str(req.get("l1_summary") or ctx.get("l1_summary") or "").strip()
    if (_yes(req.get("l2_ok")) or _yes(ctx.get("l2_ok")) or _action_ok(req.get("l2_action") or ctx.get("l2_action"))) and not (edit2 or sum2):
        return {
            "status": "REJECTED", "id": "l2", "kind": "l2",
            "missing": [{"field": "l2_edit", "hint": "send your own text in l2_edit or l2_summary. l2_ok does not accept a server draft"}],
        }
    if (_yes(req.get("l1_ok")) or _yes(ctx.get("l1_ok")) or _action_ok(req.get("l1_action") or ctx.get("l1_action"))) and not (edit1 or sum1):
        return {
            "status": "REJECTED", "id": "l1", "kind": "l1",
            "missing": [{"field": "l1_summary", "hint": "send your own text in l1_summary or l1_edit. l1_ok does not accept a server draft"}],
        }
    edit2 = edit2 or sum2
    edit1 = edit1 or sum1
    built = resp.get("summary_build") if isinstance(resp.get("summary_build"), dict) else None
    if edit2 or (edit1 and not edit2):
        if is_context and not summary_posted:
            return None
        level = "l2" if edit2 else "l1"
        if level == "l1" and resp.get("l1_error"):
            return {
                "status": "REJECTED", "id": "l1", "kind": "l1",
                "missing": [{"field": "l1_summary", "hint": _err_text(resp.get("l1_error"), "l1_summary rejected")}],
            }
        if level == "l2" and resp.get("l2_error"):
            field = "profile_review" if "profile_review" in _err_text(resp.get("l2_error"), "") else "l2_summary"
            return {
                "status": "REJECTED", "id": "l2", "kind": "l2",
                "missing": [{"field": field, "hint": _err_text(resp.get("l2_error"), "l2_summary rejected")}],
            }
        if level == "l2" and resp.get("profile_errors"):
            perr = resp.get("profile_errors")
            hint = str(perr[0])[:300] if isinstance(perr, list) and perr else str(perr)[:300]
            return {
                "status": "REJECTED", "id": "l2", "kind": "l2",
                "missing": [{"field": "profile_review", "hint": hint}],
            }
        if built and not built.get("ok"):
            missing = [{"field": "summary", "exact": str(x)} for x in (built.get("missing") or [])]
            return {"status": "REJECTED", "id": level, "kind": level, "missing": missing}
        text = edit2 or edit1
        min_len = 40 if level == "l1" else 20
        if not (built and built.get("ok")) and len(text) < min_len:
            return {
                "status": "REJECTED", "id": level, "kind": level,
                "missing": [{"field": "text", "hint": "send at least %d characters of your own summary" % min_len}],
            }
        if not_saved:
            return None
        return {"status": "ACCEPTED", "id": level, "kind": level}
    if _yes(req.get("unsealed_ack") or ctx.get("unsealed_ack")):
        if not_saved or is_context:
            return None
        return {"status": "ACCEPTED", "id": "unsealed", "kind": "unsealed"}
    duty_raw = str(req.get("duty") or ctx.get("duty") or "").strip()
    ack = str(req.get("duty_ack") or ctx.get("duty_ack") or "").strip()
    # unsealed_gap_nothing is the documented close. It does not need a long duty_reason.
    if duty_raw.split(":", 1)[0].strip().lower() in ("unsealed_gap_nothing", "unsealed_nothing"):
        if not_saved or is_context:
            return None
        return {"status": "ACCEPTED", "id": "unsealed", "kind": "unsealed"}
    reason = str(ctx.get("duty_reason") or req.get("duty_reason") or "")
    try:
        from app.duty_recipes import parse_nothing_exit, NOTHING_MIN
        parsed_nothing = parse_nothing_exit(duty=duty_raw, duty_ack=ack, duty_reason=reason)
    except Exception:
        parsed_nothing = None
        NOTHING_MIN = 5
    if parsed_nothing is not None:
        nkind, ok, _head = parsed_nothing
        if not ok:
            return {
                "status": "REJECTED",
                "id": nkind,
                "kind": nkind,
                "missing": [{"field": "duty_reason", "hint": "nothing_exit needs duty_reason of at least %d characters" % NOTHING_MIN}],
            }
        if not_saved or is_context:
            return None
        return {"status": "ACCEPTED", "id": nkind, "kind": nkind if nkind in _PRIORITY else "other"}
    if ack:
        kind = ack.split(":", 1)[0].lower()
        if kind in ("l1", "l2"):
            return {
                "status": "REJECTED", "id": kind, "kind": kind,
                "missing": [{"field": "text", "hint": "send l1_summary or l2_edit. duty_ack does not accept a summary"}],
            }
        if kind in ("profile", "pd", "prof") or kind.startswith("pd_") or kind.startswith("prof"):
            return {
                "status": "REJECTED", "id": "profile", "kind": "profile",
                "missing": [{"field": "profile", "hint": "send profile=[{op,id,reason}]. duty_ack does not change a row"}],
            }
        if kind in ("unsealed", "missed_turns", "unsealed_gap", "all"):
            if not_saved or is_context:
                return None
            return {"status": "ACCEPTED", "id": "unsealed", "kind": "unsealed"}
        norm_kind = "cube" if kind in _HARVEST_ACKS else kind
        if norm_kind in ("cube", "vote") and len(reason.strip()) < 5:
            return {
                "status": "REJECTED",
                "id": ack if kind in _HARVEST_ACKS else norm_kind,
                "kind": norm_kind,
                "missing": [{"field": "duty_reason", "hint": "duty_ack for this debt needs duty_reason of at least 5 characters"}],
            }
        if not_saved or is_context:
            return None
        return {"status": "ACCEPTED", "id": ack, "kind": norm_kind if norm_kind in _PRIORITY else "other"}
    return None


def _blank_context(resp):
    facts = resp.get("facts")
    if isinstance(facts, list):
        resp["facts"] = [f for f in facts if _prohibition(f)][:3]
    else:
        resp["facts"] = []
    resp["cubes"] = []
    for key in ("feed", "social", "l2_blocks", "l3", "l2_context"):
        if key in resp:
            resp[key] = [] if isinstance(resp.get(key), list) else ""
    profile = resp.get("profile")
    if isinstance(profile, list):
        resp["profile"] = [row for row in profile if _prohibition(row)][:3]
    if "ctx" in resp:
        resp["ctx"] = _scrub_memory(resp.get("ctx"))
    if "memory" in resp:
        resp["memory"] = {"hits": [], "shown": 0, "pool": 0}
    for key in ("recall", "facts_seen", "cube_picks"):
        if key in resp:
            resp[key] = _scrub_memory(resp.get(key))


def _scrub_memory(value):
    """Drop historical memory and keep prohibition lines."""
    if isinstance(value, list):
        return [item for item in value if _prohibition(item)][:3]
    if isinstance(value, str):
        return "\n".join(line for line in value.splitlines() if _prohibition(line))[:800]
    if isinstance(value, dict):
        kept = {}
        for key, item in value.items():
            scrubbed = _scrub_memory(item)
            if scrubbed:
                kept[key] = scrubbed
        return kept
    return ""


def _load(db, user, session):
    if not db:
        return {"miss": {}, "turn": 0, "urgent_turn": 0}
    try:
        c = sqlite3.connect(db, timeout=5)
        try:
            c.execute("CREATE TABLE IF NOT EXISTS duty_now_state (k TEXT PRIMARY KEY, v TEXT)")
            row = c.execute("SELECT v FROM duty_now_state WHERE k=?", (_key(user, session),)).fetchone()
        finally:
            c.close()
        if not row or not row[0]:
            return {"miss": {}, "turn": 0, "urgent_turn": 0}
        data = json.loads(row[0])
        if not isinstance(data, dict):
            return {"miss": {}, "turn": 0, "urgent_turn": 0}
        data.setdefault("miss", {})
        return data
    except Exception:
        return {"miss": {}, "turn": 0, "urgent_turn": 0}


def _save(db, user, session, state):
    if not db:
        return
    try:
        c = sqlite3.connect(db, timeout=5)
        try:
            c.execute("CREATE TABLE IF NOT EXISTS duty_now_state (k TEXT PRIMARY KEY, v TEXT)")
            c.execute(
                "INSERT OR REPLACE INTO duty_now_state (k, v) VALUES (?,?)",
                (_key(user, session), json.dumps(state, ensure_ascii=False)),
            )
            c.commit()
        finally:
            c.close()
    except Exception:
        return


def _key(user, session):
    return (str(user or "env") + "|" + str(session or "s"))[:160]


def _clear_miss(state, kind):
    """Zero the reminded counter for a closed debt, including unsealed aliases."""
    miss = state.setdefault("miss", {})
    miss[kind] = 0
    if kind == "unsealed":
        for alias in ("unsealed", "unsealed_gap", "missed_turns"):
            miss[alias] = 0
        if state.get("gate_kind") in ("unsealed", "unsealed_gap", "missed_turns"):
            state["gate_kind"] = ""


OVERDUE_AT = 2
_ISSUED_KINDS = ("l1", "l2", "housekeeping", "profile", "vote", "cube", "unsealed")


def record_issued(state, kind, sig="", turn_no=None):
    """Persist that a duty was actually issued (with required material) to the agent."""
    if not isinstance(state, dict) or not kind:
        return
    k = str(kind).strip().lower()
    if k in ("unsealed_gap", "missed_turns", "missed"):
        k = "unsealed"
    issued = state.setdefault("issued", {})
    t = int(turn_no if turn_no is not None else (state.get("turn") or 0))
    cur = issued.get(k) if isinstance(issued.get(k), dict) else {}
    prev_cnt = int(cur.get("count") or 0)
    miss_cnt = int((state.get("miss") or {}).get(k) or 0)
    cnt = max(prev_cnt + 1, miss_cnt, 1)
    issued[k] = {
        "issued_at": int(cur.get("issued_at") or t),
        "last_at": t,
        "count": cnt,
        "has_material": True,
        "sig": str(sig or cur.get("sig") or ""),
    }


def clear_issued(state, kind):
    """Clear a duty's issued lifecycle and miss counter when closed/snoozed/resolved."""
    if not isinstance(state, dict) or not kind:
        return
    k = str(kind).strip().lower()
    issued = state.setdefault("issued", {})
    issued.pop(k, None)
    if k in ("unsealed", "unsealed_gap", "missed_turns", "missed"):
        for alias in ("unsealed", "unsealed_gap", "missed_turns", "missed"):
            issued.pop(alias, None)
        k = "unsealed"
    _clear_miss(state, k)


def is_duty_overdue(state, kind, threshold=OVERDUE_AT):
    """True ONLY when this duty was actually issued (with material) and is overdue."""
    if not isinstance(state, dict) or not kind:
        return False
    k = str(kind).strip().lower()
    if k in ("unsealed_gap", "missed_turns", "missed"):
        k = "unsealed"
    issued = state.get("issued") if isinstance(state.get("issued"), dict) else {}
    entry = issued.get(k)
    if not isinstance(entry, dict) or not entry.get("has_material"):
        return False
    return int(entry.get("count") or 0) >= int(threshold or OVERDUE_AT)


def seal_overdue_flags(db, user, session, chain="", threshold=OVERDUE_AT):
    """Read-only lookup of overdue seal debt flags from persistent duty_now_state."""
    sess = session or ""
    ch = str(chain or "").strip()
    if ch and ch != "session":
        try:
            from app import duty_close as _dc_sc
            sc_info = _dc_sc._chain_scope_info(user or "", ch, {"chain": ch})
            sess = _dc_sc._scoped_sess(sess, ch, sc_info)
        except Exception:
            pass
    state = _load(db or "", user or "", sess)
    return {k: is_duty_overdue(state, k, threshold=threshold) for k in _ISSUED_KINDS}


_GATE_KINDS = ("l1", "l2", "profile", "unsealed", "cube", "vote")


def _l1_item_has_material(item):
    """True only when an L1 duty carries raw turns and source_event_ids."""
    if not isinstance(item, dict):
        return False
    pkg = item.get("l1_package") if isinstance(item.get("l1_package"), dict) else {}
    turns = [t for t in (pkg.get("turns") or item.get("turns") or []) if isinstance(t, dict)]
    ids = [str(x) for x in (pkg.get("source_event_ids") or item.get("source_event_ids") or []) if str(x or "").strip()]
    return bool(turns and ids)


def _profile_actionable(item):
    """True only if a profile duty names concrete rule id(s)/text(s) or a concrete candidate event/signal."""
    if not isinstance(item, dict):
        return False
    row_ids = [x for x in (item.get("row_ids") or item.get("ids") or []) if str(x or "").strip()]
    if row_ids:
        return True
    rules = [r for r in (item.get("rules") or []) if isinstance(r, dict) and (r.get("id") or r.get("text"))]
    if rules:
        return True
    dkind = str(item.get("duty_kind") or "").strip().lower()
    if dkind == "profile_candidate" and (str(item.get("event_id") or "").strip() or str(item.get("signal") or "").strip()):
        return True
    do = str(item.get("do") or "")
    if "prof:p_" in do:
        return True
    if "duty_id" in do and ("dismiss" in do or "add" in do or "confirm" in do or "retract" in do):
        return True
    return False


def _l2_item_has_text(item):
    """True when the L2 duty itself carries L1 summary text."""
    if not isinstance(item, dict):
        return False
    pkg = item.get("l2_package") if isinstance(item.get("l2_package"), dict) else {}
    rows = list(pkg.get("l1_summaries") or item.get("l2_rows") or [])
    return any(isinstance(row, dict) and str(row.get("text") or "").strip() for row in rows)


def _gateable(item, author=""):
    """Miss and GATED only for a debt the agent can actually close."""
    if not isinstance(item, dict):
        return False
    if str(item.get("id") or "") == "duty_rules":
        return False
    kind = str(item.get("kind") or "")
    if kind not in _GATE_KINDS:
        return False
    if kind == "profile" and not _profile_actionable(item):
        return False
    if kind == "l2" and not _l2_item_has_text(item):
        # No L1 text was delivered. Do not withhold memory for an id list.
        return False
    do = str(item.get("do") or "").strip()
    if do:
        return True
    # _render fills the cube close when the packet omitted do.
    if kind == "cube":
        return bool(str(author_cube(author or item.get("author_cube") or "") or "").strip())
    return False


_CARRY_BADGES = (
    ("l1", "[L1+LETTER ✗]"),
    ("l1", "[L1 ✗]"),
    ("l2", "[L2 ✗]"),
    ("housekeeping", "[CLEAN ✗]"),
    ("vote", "[VOTE ✗]"),
    ("cube", "[CUBE ✗]"),
    ("unsealed", "[GAP ✗]"),
)
_KIND_BADGES = {
    "l1": ("[L1+LETTER ✗]", "[L1 ✗]"),
    "l2": ("[L2 ✗]",),
    "housekeeping": ("[CLEAN ✗]",),
    "vote": ("[VOTE ✗]",),
    "cube": ("[CUBE ✗]",),
    "unsealed": ("[GAP ✗]",),
}
_KIND_GUIDANCE_PHRASES = {
    "l1": "l1 summary overdue",
    "l2": "l2 summary overdue",
    "housekeeping": "housekeeping overdue",
    "vote": "cube vote overdue",
    "cube": "cube duty overdue",
    "unsealed": "memory gap overdue",
}


def _shown_kind(resp):
    block = resp.get("duty_now") if isinstance(resp, dict) else None
    if not isinstance(block, dict):
        return ""
    kind = str(block.get("kind") or block.get("id") or "").strip().lower()
    if kind in ("unsealed_gap", "missed_turns", "missed"):
        return "unsealed"
    return kind


def _shown_level(resp):
    kind = _shown_kind(resp)
    return kind if kind in ("l1", "l2") else ""


def _strip_kind_guidance(resp, kind):
    """Remove overdue/close lines for a kind that was not delivered or is not overdue."""
    if not isinstance(resp, dict) or not kind:
        return
    badges = _KIND_BADGES.get(kind) or ()
    phrase = _KIND_GUIDANCE_PHRASES.get(kind) or ""
    guide = resp.get("guidance")
    if isinstance(guide, dict):
        for bucket in ("mandatory", "optional"):
            lines = guide.get(bucket)
            if not isinstance(lines, list):
                continue
            kept = []
            removed = False
            for line in lines:
                text = str(line or "")
                low = text.lower()
                if any(b in text for b in badges) or (phrase and phrase in low) or (
                    kind in ("l1", "l2") and ("close duty %s:" % kind) in low
                ):
                    removed = True
                    continue
                kept.append(line)
            if bucket == "mandatory" and not kept and removed:
                kept = ["save turn: answer and end with the server seal"]
            guide[bucket] = kept
    step = str(resp.get("next_step") or "")
    low = step.lower()
    if "accepted" not in low and (
        any(b in step for b in badges)
        or low.startswith("close duty %s" % kind)
        or (phrase and phrase in low)
    ):
        resp["next_step"] = "answer"


def _reconcile_seal_badges(resp, state, shown_kind, accepted_kind, second_turn=False):
    """Single linear seal-flag rule: show ✗ ONLY when issued (with material) and overdue.

    Never lets raw counters, deferred duties, or unissued duties leave a ✗ badge.
    Preserves ✓ badges written on this turn.
    """
    if not isinstance(resp, dict):
        return
    shown = str(shown_kind or "").strip().lower()
    accepted = str(accepted_kind or "").strip().lower()
    raw_seal = resp.get("seal")
    has_seal = isinstance(raw_seal, str) and "SKV" in raw_seal
    seal = raw_seal if has_seal else ""
    hk_rejected = resp.get("housekeeping_note") == "не засчитано"
    hk_accepted = bool(resp.get("housekeeping_ack")) and not hk_rejected
    for kind, badges in _KIND_BADGES.items():
        if kind == "l1" and has_seal and "[L1+LETTER ✓]" in seal:
            allow = False
        elif kind == "l2" and has_seal and "[L2 ✓]" in seal:
            allow = False
        elif kind == "housekeeping":
            if hk_rejected:
                allow = True
            elif hk_accepted or accepted == "housekeeping":
                allow = False
            else:
                allow = is_duty_overdue(state, "housekeeping") and (second_turn or shown == "housekeeping")
        else:
            allow = (
                accepted != kind
                and is_duty_overdue(state, kind)
                and (second_turn or shown == kind)
            )
        if allow:
            if has_seal:
                canonical = (
                    ("[L1+LETTER ✗]" if "[2 STEPS" in seal else "[L1 ✗]")
                    if kind == "l1"
                    else badges[0]
                )
                for b in badges:
                    if b != canonical and b in seal:
                        seal = seal.replace(" " + b, "").replace(b, "")
                if canonical not in seal:
                    seal = seal.rstrip() + " " + canonical
        else:
            if has_seal:
                for b in badges:
                    if b in seal:
                        seal = seal.replace(" " + b, "").replace(b, "")
            _strip_kind_guidance(resp, kind)
    if has_seal:
        resp["seal"] = seal.rstrip()


def _strip_carried_badges(resp, shown_kind, accepted_kind):
    """Backwards-compatible helper: strip L1/L2 badges when not shown or accepted."""
    if not isinstance(resp, dict):
        return
    shown = str(shown_kind or "")
    accepted = str(accepted_kind or "")
    for level in ("l1", "l2"):
        if shown == level and accepted != level:
            continue
        raw_seal = resp.get("seal")
        if isinstance(raw_seal, str) and raw_seal:
            seal = raw_seal
            for b in _KIND_BADGES[level]:
                seal = seal.replace(" " + b, "").replace(b, "")
            resp["seal"] = seal.rstrip()
        _strip_kind_guidance(resp, level)


def _enforce_one_heavy(resp, state, ctx, prev_backlog):
    """Keep at most one heavy payload on resp, rolling back backlog slot if L1 was queued."""
    try:
        from app.turn_layer import keep_one_heavy as _one_heavy
        _queued = _one_heavy(resp)
        if "l1" in _queued and state.get("l1_backlog_at") != prev_backlog:
            if prev_backlog is None:
                state.pop("l1_backlog_at", None)
            else:
                state["l1_backlog_at"] = prev_backlog
        if "profile" in _queued:
            try:
                from app import profile as _pf_hold
                _pf_hold.mark_hold_full(
                    ctx.get("user") or "",
                    ctx.get("session") or "",
                    str(ctx.get("chain") or ctx.get("chain_id") or ""),
                )
            except Exception:
                pass
        _dbq = str(ctx.get("pack_db") or "").strip()
        if _queued and _dbq:
            try:
                from app.turn_pack.core import note_heavy_queue as _note_q
                _note_q(
                    _dbq, ctx.get("user") or "", ctx.get("session") or "",
                    _queued, l2_held=("l2" in _queued),
                )
            except Exception:
                pass
    except Exception:
        pass


def apply(resp, ctx=None):
    """Fold the reminder blocks into one duty_now. Gate facts and cubes from the 4th miss.

    Never drops the seal, the saved flag, prohibition lines, or duty_now.
    A close in this same call lifts the gate. urgent_context works once per 10 turns.
    Stop and rollback directives are not gated. verbose keeps the old blocks.
    """
    if not isinstance(resp, dict):
        return resp
    if resp.get("status") == 401:
        return resp
    ctx = dict(ctx or {})
    summary_posted = bool(resp.pop("_summary_posted", False) or ctx.get("_summary_posted"))
    ctx["_summary_posted"] = summary_posted
    rate_just = resp.pop("rate_nudged_now", None)
    if rate_just is None:
        rate_just = take_rate_nudged()
    req = request()
    for name in ("l2_edit", "l1_edit", "l1_summary", "l2_summary", "l1_ok", "l2_ok", "l1_action", "l2_action", "duty_ack", "unsealed_ack", "urgent_context", "profile_sent", "duty_reason", "duty"):
        if name not in ctx and name in req:
            ctx[name] = req[name]
    _chain = str(ctx.get("chain") or ctx.get("chain_id") or "").strip()
    _state_sess = ctx.get("session") or ""
    if _chain and _chain != "session":
        try:
            from app import duty_close as _dc_sc
            _sc_info = _dc_sc._chain_scope_info(ctx.get("user") or "", _chain, ctx)
            _state_sess = _dc_sc._scoped_sess(_state_sess, _chain, _sc_info)
        except Exception:
            pass
    own_state = "state" not in ctx
    state = ctx["state"] if not own_state else _load(ctx.get("state_db") or "", ctx.get("user") or "", _state_sess)
    replaced = False
    if not isinstance(state, dict):
        state = {"miss": {}, "turn": 0, "urgent_turn": 0}
        replaced = True
    state.setdefault("miss", {})
    second_turn = bool(ctx.get("second_turn"))
    dup_step1 = bool(ctx.get("duplicate_step_one"))
    mode = str(resp.get("mode") or "")
    is_context = mode == "context" or mode.startswith("context+")
    is_aux_mode = mode in ("recap", "event")
    not_saved = (not is_context) and ((resp.get("saved") is False) or (str(resp.get("verdict") or "") == "revise"))
    count_turn = (not second_turn) and (not dup_step1) and (not is_aux_mode) and (not not_saved)
    if count_turn:
        state["turn"] = int(state.get("turn") or 0) + 1
    else:
        state["turn"] = int(state.get("turn") or 0)
    result = _close_result(resp, ctx)
    accepted = bool(result) and str(result.get("status") or "").startswith("ACCEPTED")
    if result:
        resp["duty_result"] = {k: v for k, v in result.items() if k != "kind"}
        kind = result.get("kind") or "other"
        if accepted:
            clear_issued(state, kind)
            state["rejected"] = None
            state["gate_kind"] = ""
            if kind == "sync":
                sig = _sync_sig(resp)
                if sig:
                    state["sync_closed_sig"] = sig
                    state["sync_closed_turn"] = int(state.get("turn") or 0)
            elif kind in ("l1", "l2"):
                if kind == "l1":
                    state["l1_backlog_at"] = int(state.get("turn") or 0)
                sd = resp.get("summary_due") if isinstance(resp.get("summary_due"), dict) else {}
                raw_ids = sd.get("l1_source_event_ids") if kind == "l1" else (sd.get("l2_source_event_ids") or sd.get("l1_source_event_ids"))
                sig = ",".join(_ids_of(raw_ids or ""))
                nu = state.setdefault("nothing_until", {})
                nu[kind] = {"until": int(state.get("turn") or 0) + 6, "sig": sig}
                try:
                    from app import duty_close as _dc
                    nag_db = os.environ.get("SKV_TURN_PACK_DB") or ctx.get("pack_db") or ""
                    if not nag_db:
                        try:
                            from app.turn_pack import pack_db_for_server as _tp_db
                            nag_db = _tp_db()
                        except Exception:
                            nag_db = ""
                    if not nag_db:
                        nag_db = ctx.get("state_db") or ""
                    if nag_db:
                        nag_row = _dc._load(nag_db, ctx.get("user") or "", _state_sess, kind)
                        if nag_row.get("ignored") or nag_row.get("auto") or nag_row.get("last_shown"):
                            nag_row["ignored"] = 0
                            nag_row["auto"] = 0
                            nag_row["last_shown"] = 0
                            _dc._save(nag_db, ctx.get("user") or "", _state_sess, kind, nag_row)
                except Exception:
                    pass
        else:
            state["rejected"] = {"id": result.get("id") or kind, "kind": kind, "missing": result.get("missing") or []}
    if resp.get("l1_closed") or resp.get("l1_snoozed"):
        clear_issued(state, "l1")
    if resp.get("l2_closed") or resp.get("l2_snoozed"):
        clear_issued(state, "l2")
    if resp.get("housekeeping_ack") and resp.get("housekeeping_note") != "не засчитано":
        clear_issued(state, "housekeeping")
    recap = ctx.get("recap") if "recap" in ctx else req.get("recap")
    recap_closed_unsealed = False
    _still_missed = any(
        isinstance(d, dict) and str(d.get("id") or "") == "missed_turns" and int(d.get("n") or 0) > 0
        for d in (resp.get("duties") or [])
    )
    if recap not in (None, "", [], {}) and not is_aux_mode and (not is_context or int(resp.get("recap_saved") or 0) > 0) and not not_saved and not _still_missed:
        sig = _sync_sig(resp)
        if sig:
            state["sync_closed_sig"] = sig
            state["sync_closed_turn"] = int(state.get("turn") or 0)
        # A saved recap is how an unsealed gap is closed. The miss counter must not survive it.
        # A partial recap leaves remaining missed_turns in duties; keep that duty.
        clear_issued(state, "unsealed")
        recap_closed_unsealed = True
    if second_turn:
        try:
            from app.cubes_v2 import finish_rate_hint
            finish_rate_hint(
                ctx.get("user") or "",
                False,
                cubes=rate_just,
                db=ctx.get("shared_db") or "",
            )
        except Exception:
            pass
        resp.pop("duty_now", None)
        resp.pop("context_gate", None)
        resp.pop("gate_info", None)
        rejected_now = bool(result and result.get("status") == "REJECTED")
        if accepted:
            kind = str(result.get("kind") or "duty")
            resp["next_step"] = "%s accepted." % kind.upper()
        elif not rejected_now:
            resp["next_step"] = "answer"
        _acc = str(result.get("kind") or "") if accepted else ""
        due_now = resp.get("summary_due") if isinstance(resp.get("summary_due"), dict) else {}
        _prev_backlog = state.get("l1_backlog_at")
        publish_summary_material(resp, state, second_turn=True, skip_kind=_acc)
        if isinstance(resp.get("l1_material"), dict) and _l1_old_debt(due_now):
            state["l1_backlog_at"] = int(state.get("turn") or 0)
        _enforce_one_heavy(resp, state, ctx, _prev_backlog)
        # Keep a due per-agent cube_harvest alive on step 2 even when duties are stripped.
        _due_harvest = None
        if _acc != "cube":
            if isinstance(resp.get("cube_harvest"), dict) and resp["cube_harvest"].get("due"):
                _due_harvest = resp["cube_harvest"]
            else:
                for _d in (resp.get("duties") or []):
                    if isinstance(_d, dict) and (_d.get("duty") == "cube_harvest" or _d.get("id") == "cube_harvest") and _d.get("due", True):
                        _due_harvest = _d
                        break
        else:
            resp.pop("cube_harvest", None)
        if not ctx.get("verbose"):
            for key in _DROP:
                resp.pop(key, None)
        if _due_harvest is not None:
            resp["cube_harvest"] = _due_harvest
        if own_state:
            _save(ctx.get("state_db") or "", ctx.get("user") or "", _state_sess, state)
        elif replaced and isinstance(ctx.get("state"), dict):
            ctx["state"].clear()
            ctx["state"].update(state)
        _reconcile_seal_badges(resp, state, "", _acc, second_turn=True)
        try:
            from app.housekeeping import strip_accepted_badge as _strip_clean
            _strip_clean(resp)
        except Exception:
            pass
        return resp
    items = collect(resp, state)
    if accepted:
        kind = result.get("kind")
        items = [item for item in items if item.get("kind") != kind and str(item.get("id")) != str(result.get("id"))]
    if recap_closed_unsealed:
        items = [item for item in items if item.get("kind") != "unsealed"]
    chosen, queued = pick(items, state)
    message = ctx.get("message") or req.get("message") or ""
    bypass = _directive(message)
    urgent = _yes(ctx.get("urgent_context"))
    if urgent and not bypass:
        cur_turn = int(state.get("turn") or 0)
        last = int(state.get("urgent_turn") or 0)
        if state.get("urgent_open") and not is_context:
            bypass = True
            state.pop("urgent_open", None)
            resp["urgent_context"] = "used"
        elif last == 0 or cur_turn - last >= URGENT_EVERY:
            bypass = True
            state["urgent_turn"] = cur_turn
            if is_context:
                state["urgent_open"] = True
            resp["urgent_context"] = "used"
        else:
            resp["urgent_context"] = "spent"
    elif not is_context and state.get("urgent_open"):
        state.pop("urgent_open", None)
    rejected_now = bool(result and result.get("status") == "REJECTED")
    closed_chosen = bool(
        accepted and chosen and (
            chosen.get("kind") == result.get("kind") or str(chosen.get("id")) == str(result.get("id"))
        )
    )
    author = ctx.get("author_cube") or ""
    shown = _render(chosen, state, queued, author) if chosen else None
    if shown and not str(shown.get("do") or "").strip():
        shown = None
        chosen = None
    gateable = bool(shown and chosen and _gateable(chosen, author) and str(shown.get("do") or "").strip())
    _pre_miss_kind = ""
    _pre_miss_val = 0
    _pre_gate_kind = state.get("gate_kind") or ""
    if chosen and gateable and count_turn and not rejected_now and not closed_chosen:
        kind = chosen.get("kind") or "other"
        _pre_miss_kind = kind
        _pre_miss_val = int(state["miss"].get(kind) or 0)
        state["miss"][kind] = _pre_miss_val + 1
        if int(state["miss"][kind]) >= _gate_at(kind):
            state["gate_kind"] = kind
    gated = False
    # A close in this call lifts the gate even when another debt remains.
    # A REJECTED close gets one full turn before the counter moves.
    # duty_rules, kind other, and an empty do never count and never hide context.
    if chosen and gateable and not bypass and not rejected_now and not accepted:
        kind = chosen.get("kind") or "other"
        gated = int(state["miss"].get(kind) or 0) >= _gate_at(kind)
    if gated:
        _blank_context(resp)
        resp["context_gate"] = "GATED"
    else:
        if state.get("gate_kind") and (not chosen or not gateable or state.get("gate_kind") not in _GATE_KINDS):
            state["gate_kind"] = ""
        resp.pop("context_gate", None)
        resp.pop("gate_info", None)
    if chosen and shown:
        shown["reminded"] = int(state["miss"].get(chosen.get("kind") or "other") or 0)
        if (
            str(chosen.get("kind") or "") == "l1"
            and int(shown["reminded"]) >= L1_FOCUS_AT
            and not gated
        ):
            do = str(shown.get("do") or "").strip()
            shown["do"] = _L1_FOCUS if not do or do.startswith("FOCUS:") else (_L1_FOCUS + " " + do)
        resp["duty_now"] = shown
        resp["next_step"] = shown.get("do") or ""
        if gated:
            resp["gate_info"] = {
                "withheld": ["memory.hits", "facts", "ctx", "cubes"],
                "why": "debt '%s' (%s) open for %s turns (gate_at=%s)" % (
                    shown.get("id") or chosen.get("id") or "",
                    shown.get("kind") or chosen.get("kind") or "",
                    int(shown.get("reminded") or 0),
                    _gate_at(chosen.get("kind") or ""),
                ),
                "unlock_call": str(shown.get("do") or ""),
            }
    else:
        resp.pop("duty_now", None)
        if accepted:
            kind = str(result.get("kind") or "")
            step = str(resp.get("next_step") or "")
            if kind and step.startswith("close duty %s" % kind):
                resp["next_step"] = "%s accepted." % kind.upper()
    try:
        from app.cubes_v2 import finish_rate_hint
        finish_rate_hint(
            ctx.get("user") or "",
            bool(chosen and chosen.get("kind") == "vote"),
            cubes=rate_just,
            db=ctx.get("shared_db") or "",
        )
    except Exception:
        pass
    showing_l1 = bool(shown and str(shown.get("kind") or "") == "l1")
    due_now = resp.get("summary_due") if isinstance(resp.get("summary_due"), dict) else {}
    if not showing_l1 and _l1_old_debt(due_now) and _backlog_l1_quiet(state):
        _hold_l1_raw(resp)
    _prev_backlog = state.get("l1_backlog_at")
    _acc = str(result.get("kind") or "") if accepted else ""
    publish_summary_material(resp, state, second_turn=False, skip_kind=_acc)
    _had_l1_mat_pre = isinstance(resp.get("l1_material"), dict)
    _had_l2_mat_pre = isinstance(resp.get("l2_material"), dict)
    if _l1_old_debt(due_now, shown) and (showing_l1 or _had_l1_mat_pre):
        state["l1_backlog_at"] = int(state.get("turn") or 0)
    _enforce_one_heavy(resp, state, ctx, _prev_backlog)
    # Single linear rule: if keep_one_heavy stripped l1_material/l2_material,
    # the summary duty was NOT delivered on this turn (roll back miss & drop duty_now).
    # And for seal flags, record_issued() ONLY fires for L1/L2 when material is actually present.
    _dn_cur = resp.get("duty_now") if isinstance(resp.get("duty_now"), dict) else None
    _dn_kind = str((_dn_cur or {}).get("kind") or "").strip().lower()
    _l1m = resp.get("l1_material")
    _has_l1_mat = bool(isinstance(_l1m, dict) and _l1m.get("turns") and _l1m.get("source_event_ids"))
    _l2m = resp.get("l2_material")
    _has_l2_mat = bool(isinstance(_l2m, dict) and _l2m.get("l1_summaries"))
    if _dn_kind == "l1" and _had_l1_mat_pre and not _has_l1_mat:
        if _pre_miss_kind == "l1":
            state["miss"]["l1"] = _pre_miss_val
            state["gate_kind"] = _pre_gate_kind
        resp.pop("duty_now", None)
        _strip_kind_guidance(resp, "l1")
        _dn_cur = None
        _dn_kind = ""
    elif _dn_kind == "l2" and _had_l2_mat_pre and not _has_l2_mat:
        if _pre_miss_kind == "l2":
            state["miss"]["l2"] = _pre_miss_val
            state["gate_kind"] = _pre_gate_kind
        resp.pop("duty_now", None)
        _strip_kind_guidance(resp, "l2")
        _dn_cur = None
        _dn_kind = ""
    if _dn_cur and _dn_kind and count_turn and not rejected_now and not closed_chosen:
        _mat_ok = (
            _has_l1_mat if _dn_kind == "l1"
            else (_has_l2_mat if _dn_kind == "l2" else True)
        )
        if _mat_ok:
            _sig = ""
            if _dn_kind in ("l1", "l2") and isinstance(_dn_cur.get("draft"), dict):
                _sig = ",".join(str(x) for x in (_dn_cur["draft"].get("source_event_ids") or []))
            record_issued(state, _dn_kind, sig=_sig, turn_no=state.get("turn"))
    if _dn_cur and _dn_kind == "profile" and ctx.get("user"):
        try:
            from app import profile as _pf_iss
            _pf_iss.mark_duties_issued(ctx.get("user") or "", [str(_dn_cur.get("id") or "")])
        except Exception:
            pass
    if not ctx.get("verbose"):
        for key in _DROP:
            resp.pop(key, None)
    if own_state:
        _save(ctx.get("state_db") or "", ctx.get("user") or "", _state_sess, state)
    elif replaced and isinstance(ctx.get("state"), dict):
        ctx["state"].clear()
        ctx["state"].update(state)
    _reconcile_seal_badges(resp, state, _shown_kind(resp), _acc, second_turn=False)
    try:
        from app.housekeeping import strip_accepted_badge as _strip_clean
        _strip_clean(resp)
    except Exception:
        pass
    return resp
